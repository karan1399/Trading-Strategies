# Adversarial Audit — 542d Enriched Research Stack @ `792c4c38e`

Scope: `scripts/enrich_cryptohft_48_542d.py`, `research/rea_tick_reversal_root_cause.py`,
`research/rea_l2_wall_verify_and_spot_perp_5m.py`, `research/rea_542d_enriched_backtest.py`,
`research/plot_combined_equity_522d.py`, `research/ab_h1_ema233_vs_h4_ema233.py`,
shared helpers in `research/rea_reversal_70wr_lab.py` / `research/rea_redteam_and_spotperp_audit.py`.
Every claim below is tagged **[VERIFIED-CODE]** (read in source at this commit), **[VERIFIED-MATH]**
(recomputed), **[VERIFIED-DATA]** (recomputed from committed parquets: Delta 1H/4H + Bybit public splice),
or **[HYPOTHESIS]** (cannot be verified from the repo).

---

## 1. What is actually clean (credit where due)

- **[VERIFIED-CODE] The causal core is genuinely causal.**
  - `rea_reversal_70wr_lab.py:93-108` `fast_posmed_z` window is `arr[i-win:i]` (excludes bar *i*), positive-only median, floored σ=0.15 — no future leak.
  - `rea_reversal_70wr_lab.py:216-224` and `ab_h1_ema233_vs_h4_ema233.py:49-54` map EMA233 with bucket `b-1` (**prior completed** H4/H1 bar). Correct.
  - `rea_542d_enriched_backtest.py:210` sweep entry `ep = op[i+1]`; `:275/:169` live entries at `ts[conf]+1800` = open of the bar after the confirming close; `enrich_cryptohft_48_542d.py:107` confirms `ts` is Binance **bar-open** time. Consistent.
  - `sim_5m_exit` (`rea_reversal_70wr_lab.py:152-205`): SL checked **first** on every 5m bar, trail updates only after the bar's favourable extreme (effective next bar). Conservative and correct.
  - `hi_e` accumulation (`plot_combined_equity_522d.py:164-167`) only spans bars `i..conf`, all closed before entry.
  - Split purges: 12h at boundaries (`rea_542d_enriched_backtest.py:44`, `ab_h1...:46`).
  - `prem_close_bp`, `oi_usd` (last 5m value inside the 30m bucket, `enrich...:234-241`), footprint (rolled 15m→30m, `enrich...:263-297`), DVOL (`merge_asof` backward, `enrich...:308-312`) — all knowable at bar close.
- **[VERIFIED-MATH] Your own impossibility arithmetic is right.** Symmetric random walk, 1R stop / 2R target → P(TP first)=1/(1+2)=33.3%; WR 70% @ 2R ⇒ PF=(0.7·2)/(0.3·1)=4.67. No argument.
- **[VERIFIED-CODE] 5m SL-first, 10bp RT + 0.10R stop slip, 20bp + 0.15R stress** are implemented as claimed (`sim_5m_exit` rt_bp/slip_r args; `plot_combined...:174-175`).

## 2. P0 — things that can invalidate the headline numbers

### P0-1. DSR `M=45` is a fiction; honest M collapses DSR far below the 95% target. **[VERIFIED-MATH]**
`ab_h1_ema233_vs_h4_ema233.py:88` hard-codes `m_trials=45`; `rea_542d_enriched_backtest.py:403` uses 40.
But the search that produced the C6/H4_BOTH config is not 45 trials: `optimize_coinglass_liq_bos_exhaustive.py:784-825` alone runs a 144-combo joint grid + axes A–I + per-asset winners (≈8×32 more), and ~59 research scripts contain comparable sweeps. A defensible M is **10³–10⁵** (the 70,559 sweep count is a different population — factor tests — but the *config* search is easily ≥1,000).

DSR recomputed with your exact `deflated_sharpe` on your reported H4_BOTH stats (+152.0R, SR_ann 2.34, T=522):

| M | 45 | 100 | 500 | 1,000 | 5,000 | 20,000 | 70,559 |
|---|----|-----|-----|-------|-------|--------|--------|
| DSR | 71–72% | 60–61% | 39–40% | 31–32% | 17–19% | 10–11% | 5–7% |

(skew 0–1, kurtosis 3–6 bracketed; robust to both.) Even the M=1000 column — still generous —
puts DSR ≈ 31%, nowhere near 95%. **Conclusion: "DSR=81.3–81.4%" is an artifact of M=45; the true
deflated confidence is a coin flip at best.** The 20bp stress variant (+98.8R) is below 50% already at M=45.
**Fix:** maintain a trials ledger (every config ever scored, in every script, appended automatically), set M from it.

### P0-2. "FINAL_OOS 2026-08..12-04" is not out-of-sample for the *gate combination*. **[VERIFIED-CODE]**
The short-leg combo `fd4h>0 & sd4h<0 & prem<0 & upw≥0.35 & BTC≤-5%` is rule "5. SPOTPERP+PREM+WICK+BTC_BEAR5"
in `rea_542d_enriched_backtest.py:389`, one of 9 short rules printed on the **full** 2025-07..2026-12-04 window
in the same run that also prints IS/VAL/OOS (`:394-403`). The final combo was picked in Dec 2026 after all three
splits were visible. Same for the long leg (`:428-433`, L0–L3) and for the 10 H1/H4 variants in
`ab_h1...:229-240`. The split labels describe *parameter freeze* for the 30m/BOS/exit machinery (which genuinely
predates Aug 2026), not the regime gates. **Any statement of the form "OOS +97.5R" must be re-labelled
"post-hoc split of an in-sample-selected config."** The only clean OOS you have is 2026-12-05..25 (30m SL-first),
which is 3 weeks and ~30 trades — treat it as the first honest OOS.

### P0-3. The strategy definition is not invariant to filter placement (+6.9R swing). **[VERIFIED-CODE]**
- `plot_combined_equity_522d.py:181` puts the trend filter **inside the trigger** (`lz[i]>1.75 and cl[i]>e233[i]`), so sub-EMA events never exist and the per-asset cooldown `skip_l` (`:196`) evolves on the filtered timeline.
- `ab_h1_ema233_vs_h4_ema233.py:192` deliberately drops that trigger filter and applies trend gates **after** the pool is built (`:230-240`).
- Because `run_c6_portfolio` (`rea_redteam_and_spotperp_audit.py:87-105`) allocates the 6 slots chronologically and skipped-when-full signals are dropped (not queued), any change in the event pool reshuffles which later signals get slots.
Net effect: same intended strategy, +145.1R vs +152.0R. That 4.5% of headline P&L is **methodology noise**, and it means any A/B difference smaller than ~7R between gate variants is uninterpretable. **Fix:** freeze ONE canonical pipeline (pool-first, filter-after, single cooldown state machine — the `ab_h1` pattern), regenerate all headline numbers from it, and assert in CI that the two placements agree (they won't until the trigger-time filter is removed).

### P0-4. Winner's curse on `H1_BTC(-5/+0.5)` (PF 2.15 on n=94). **[VERIFIED-DATA + VERIFIED-CODE]**
`ab_h1...:229-240` tests 10 gate variants; the H1_BTC short leg is a **9.1%-occupancy** state
(recomputed: P(BTC H1 de233 ≤ −5%) = 9.13% of 1h bars, 2025-07..2026-11, Delta feed). n=94 trades, PF 2.15 →
the 95% CI on PF at that n is roughly [1.4, 3.6] (bootstrap it). Picking the max of 10 correlated variants and
reading its OOS split as confirmation is exactly how PF 2.15 becomes PF 1.6 live. **Do not promote H1_BTC
on this evidence alone.**

## 3. P1 — real but survivable

- **P1-1. Clustered, overlapping samples inflate the root-cause p-values.** **[VERIFIED-CODE]**
  `rea_542d_enriched_backtest.py:198-261` samples every sweep candle with only an 8-bar per-side cooldown;
  one cascade produces dozens of correlated rows; `mannwhitneyu` + BH-FDR (`:361-374`) assume independence.
  With d≈0.04 and effective-N ≪ 70,559, "q<0.05" is overstated. The IS/VAL/OOS sign-consistency screen is the
  honest part — keep that, drop the p-value rhetoric. **Fix:** cluster-bootstrap by (sym, cascade-id) or by day.
- **P1-2. The factor sweep conditions on resolution.** **[VERIFIED-CODE]** `:213-218` drops `lab=-1`
  (no barrier within 8h). Ranking factors on "resolved within 8h" is fine, but never quote these AUCs as
  trade-level edge; slow-grind candles are systematically excluded.
- **P1-3. Universe selection is data-quality-based.** **[VERIFIED-CODE]**
  `load_spot_crypto_syms` (`:79-89`, and `plot_combined...:116-124`) keeps assets with ≥85% non-null
  `spot_delta_usd` over the **full** window, then intersects with the pre-existing 22-asset BF5 set.
  Not performance-picking, but it tilts toward assets that maintained clean Binance feeds (liquid survivors).
  Delisted perps absent from CryptoHFT are a further **[HYPOTHESIS]** survivorship channel I cannot quantify from the repo.
- **P1-4. Two inconsistent daily-P&L bases.** **[VERIFIED-CODE]** SR=2.34 is calendar-day
  (`plot_combined...:74-77`, zero-filled) — correct; DSR=81.3% is computed on **active days only**
  (`rea_redteam...:119`, `ab_h1...:87`) which raises daily SR. Pick the calendar-day series for both.
  (Also remove the dead line at `rea_redteam...:77` — `sr0 = math.sqrt(1.0/max(1,T)) * 0.0` computes
  nothing and the stray comment invites misreads.)
- **P1-5. Hidden exit machinery must be replicated live.** **[VERIFIED-CODE]** `sim_5m_exit:149` gives
  USER_TRAIL a **hard 8R TP** and `:117` a 5-day timeout at last close. If `:3058` runs an uncapped trail,
  backtest/live parity breaks on the right tail (the sim is the conservative side, but parity must be asserted).
- **P1-6. `mkt_imb24` has composition drift.** **[VERIFIED-CODE]** `build_btc_regime:227-234` sums whatever
  48 parquets exist; assets with shorter history shrink early-period totals. Harmless for gating, but recompute
  with a fixed asset set if you ever threshold its level (the live `MKT_IMB_24H` veto at
  `coinglass_live_3058/engine.py:113-114` does exactly that — audit its asset count daily).

## 4. P2 — hygiene

- `run_c6_portfolio:97` frees a slot when `exit_ts == next entry ts` (same-5m-bar double count); `:102` defaults missing exit to +4h.
- 5m gap drops (`k0 is None`, `ab_h1...:176`) silently delete trades — log them.
- `rea_542d:260-261` cooldown only advances on resolved samples in Part 1 (fine, but document).
- `plot_combined...:37` hard-codes a Windows `ART_DIR` (`C:\Users\SIGMA\.gemini\antigravity\...`) — breaks on any other machine; make it an env var with repo-local fallback.

## 5. Empirical add-ons from committed data (Delta 1H + Bybit splice, 2025-07-01..2026-12-25)

Method note: BTC feed is Delta BTCUSD perp extended with Bybit public 1h klines (ratio-spliced on the
2026-11-13..27 overlap). Same instrument class, not the Binance feed your gates use — directional conclusions
hold, exact numbers will not match your 30m pipeline. Script: `research/rea_narrative_v2_detectors.py` (Part B
of the standalone audit harness, kept in this PR's companion analysis).

1. **`BTC H4 ≤ −5%` is not "deep bear" — it is the median state.** BTC H4 de233 distribution 2025-07..2026-11:
   std 7.10%, **p50 = −5.13%**, P(≤−5%)=25.7%, P(>0.5%)=38.4%. The H4_BOTH gate is effectively a *sign filter
   with a 34% dead zone*, not a stress detector. H1 de233: std 3.54%, P(≤−5%)=9.13% — a genuine fast-crash detector.
2. **The Dec 05–21 squeeze: H4 gates never leave SHORT_ok.** All H4-based gates (fixed −5/+0.5 and
   ATR-normalized z4 at matched occupancy, and even z4 at −2.0) sat in SHORT_ok for the entire 12-05..12-22
   window (BTC 45.5k → 41.3k → 45.0k). The H1 gate exited SHORT on **12-09** (fixed) / **12-07** (z1) and went
   LONG_ok on 12-19. Your H1_BTC out-performance is a *state-exit-speed* property of the 9.7-day EMA, nothing mystical.
3. **ATR-normalization does NOT fix the lag.** Occupancy-matched adaptive z4 = (C−EMA233_H4)/ATR14_H4
   (thresholds −5.61σ/+0.67σ fit on IS) reproduces the fixed gate almost exactly (30.4/36.6/32.9% vs
   29.9/36.3/33.8% occupancy; same non-exit in December). The lag lives in the 39-day EMA lookback, not in the
   %-of-price units. If you want faster exits, shorten the EMA or add an orthogonal fast kill-switch —
   do not spend a parameter on ATR normalization alone.
4. **Why asset-H1 kills longs (chasing test, 4 majors pooled):** next-48h forward returns conditioned on
   asset H1 distance show **no positive bucket** (best: 0..+0.5% → +5bp; the >+0.5% bucket your long gate
   requires → +4bp ≈ 0). Conditioned on **BTC H4** distance, the 0..+0.5% bucket → +78bp and +0.5..+3% → +43bp.
   I.e., BTC-vs-slow-trend carries the conditioning information; the asset's own fast distance is
   already-moved noise that selects post-bounce exhaustion entries.
5. **Dead zone is one-third of all time** (33.8%) and flips ≈234×/yr — a "Narrative of the Day" that changes
   state every 1.5 days on average needs hysteresis or a slower decision cadence.

## 6. Answers to your five questions

**Q1 (are we fooling ourselves?):** Yes, in three specific places: DSR M=45 (P0-1), "OOS" labelling of the gate
combo (P0-2), and filter-placement non-invariance (P0-3). The execution simulation itself is clean.

**Q2 (3 causal low-parameter Narrative-of-the-Day detectors)** — implemented in
`research/rea_narrative_v2_detectors.py`, all computed from columns you already enrich, all strictly causal:

- **D1 `FLOW_DIV_REGIME` (0 new params; windows fixed 4h/24h).** Market-aggregate spot-minus-perp delta:
  `flow_div_4h = Σ_{48a} spot_delta_usd(4h) − Σ fut_delta_usd(4h)`. LONG_OK: `flow_div_4h > 0` and spot 4h sum > 0
  (spot-led demand). SHORT_OK: `flow_div_4h < 0` and perp 4h sum > 0 (leverage-led). Else MIXED (no trade).
  Rationale: your per-signal SPOTPERP gate failed, but that was per-asset per-bar; the market-aggregate,
  multi-hour version is a different object and is the only place your verified `fut_imb4h_rev` and
  `prem_end_rev_bp` drivers can act as a *regime* rather than a micro-trigger.
- **D2 `OI_PRICE_REGIME` (0 new params; 4h window, sign only).** BTC OI_chg4 sign × BTC 4h return sign:
  OI↑P↓ = long-flush (reversal-LONG lane armed after LiqZ spike); OI↓P↑ = short-covering (reversal-SHORT armed);
  OI↑P↑ = continuation lane armed (the chop-zone breakout lane); OI↓P↓ = deleveraging chop → KILL ALL.
  Built directly on your split-stable `oi_chg4` driver.
- **D3 `LIQ_EXHAUSTION_GATE` (windows fixed 1h/24h).** Using market-wide liq imbalance at 1h and 24h:
  cascade-active = |imb1h| > 0.6 with |imb24h| > 0.35 same sign → block counter-trend reversal entries
  (knife-catch protection); exhaustion = |imb24h| > 0.35 while |imb1h| < 0.35 (deceleration) → reversal lane
  opens. This is the fast kill-switch your H4 gate lacks — in December terms it would have re-opened within
  hours of the 41.3k low instead of never.
- Optional veto (not a detector): CPI/FOMC/NFP ±90min no-new-entries windows. Zero fitted parameters, pure
  risk control. **[HYPOTHESIS] until you assemble the calendar series — none of the tested external macro
  (DXY/US10Y/ETF flows) has ever been in a backtest, so treat all of Section-4-of-your-brief ideas as
  unvalidated until D1–D3 are measured first.**

**Q3 (H1 asymmetry + adaptive distance):** Structural answer: BTC is the common factor; its fast distance from
a 9.7-day EMA measures *how hard the market just fell* (9th-percentile event → cascade already flushed →
failed-squeeze shorts after BOS confirmation are harvesting the post-flush drift). An asset's own fast distance
is mostly idiosyncratic bounce — requiring asset H1 > +0.5% for longs admits only assets that **already reverted**,
which is chasing (see §5.4: forward-48h ≈ 0 in exactly that bucket). Adaptive verdict: **ATR-normalization with
matched occupancy is a no-op on the lag** (§5.3); the improvement you measured for H1_BTC comes from the shorter
lookback. Test z1 = (C−EMA233_H1)/ATR14_H1 in the new script, but expect the *fixed* −5% H1 threshold to already
capture it because H1 σ is stable (3.54%).

**Q4 (≤5 falsifiable experiments)** — exact specs, entry/exit/falsification/expected failure in the docstring of
`research/rea_narrative_v2_detectors.py`:
1. `E1_ADAPT_Z1` — replace fixed −5/+0.5 with IS-quantile-matched z1 thresholds on the same pools.
2. `E2_OI_REGIME_GATE` — D2 as a veto on the existing C6 H4_BOTH pools.
3. `E3_LIQ_EXHAUST` — D3 timing: only take reversal entries in the deceleration state.
4. `E4_CHOP_BREAKOUT` — dead-zone-only 30m Donchian-20 breakout + `oi_chg4>0`, SL 1.5·ATR30, strict 2R —
   the continuation lane you currently leave unharvested.
5. `E1b_DSR_LEDGER` — not a strategy: re-score every historical config into a trials ledger and restate DSR
   with the honest M. Mandatory before any capital.

**Q5 (deploy verdict):** **H4_BOTH as DRY-only shadow lane in `:3058` — yes, now, with conditions; H1_BTC — no.**
H4_BOTH is more diversified (264S/307L vs 94S/310L), its gate is a stable sign filter, and its Dec-05..25 30m
extension is the first real OOS you have. H1_BTC's PF 2.15 rests on n=94 in a 9%-occupancy state chosen from 10
variants (P0-4). Mandatory before flipping the lane on (all checkable in `coinglass_live_3058/`):
1. Fix P0-3 first: one canonical pool-first pipeline; regen the headline numbers; commit the trade CSV.
2. Live-parity assertions: prior-closed H4 bucket EMA (matches `engine.py` `_compute_1h_ema233_series`
   semantics — verify bucket boundary = UTC 4h, prior-completed), `fast_posmed_z` w=288 identical,
   SL ≥ 3.0·ATR30 from `atr[conf]`, USER_TRAIL **with the 8R cap and 5d timeout** replicated.
3. Kill-switch: halt lane on rolling-30-trade PF < 0.9 **or** lane DD > 12R **or** 20 consecutive DRY days with
   fill-vs-sim slippage > 0.05R median.
4. DSR restated with honest M (expect < 50% — that's fine for a DRY lane, it is disqualifying for real risk).
5. 60 DRY days minimum; require DRY R/trade within 15% of backtest before any real-risk conversation.

## 7. Priority fix list

| P | Fix | Test |
|---|-----|------|
| P0 | Trials ledger + honest DSR M | `tests/test_dsr_ledger.py`: ledger file exists, M ≥ count, DSR recomputed |
| P0 | Re-label OOS claims; treat 2026-12-05..25 as only true OOS | doc change + report regeneration |
| P0 | Canonical pool-first pipeline; delete trigger-time trend filter | `tests/test_c6_portfolio_semantics.py` (this PR) pins the current semantics and documents the non-invariance; it must start failing (i.e. placements agree) only after the unification lands |
| P1 | Cluster-bootstrap the root-cause table | re-run `rea_542d` Part 1 with day-cluster bootstrap; sign-consistency must survive |
| P1 | Calendar-day basis for both SR and DSR | assert same `daily` series feeds both |
| P1 | Log dropped 5m-gap entries | counter in output |
| P2 | `ART_DIR` env override; remove dead `sr0` line (`rea_redteam...:77`) | import test on non-Windows |

— Audited by the skeptical quant reviewer, 2026-12-25. Blunt on purpose; the execution engine is the strongest
part of this stack — the statistics around it are the weak part.
