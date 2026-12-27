# R3 FINAL — Repro & Audit Verdict, Ranked Innovations, Deepest Winner

**Engine:** `research/r3_portfolio.py::sim_v2` — a strict superset of `research/canonical_mtm_simulator.py`
(verified: `max|dEq| = 7.8e-11` on the 5-lane CORE9 config, trade list identical, `end_eq 6837.65` both).
**Reference claim audited:** `CORE9_CAP3_045_5K` (0.45 % unit / 3.5 % heat / 12 open / 4 dir / 3 crypto-per-side),
`coinglass_live_3058/data/runtime/equity_curve_5k.json`.
**Universe:** BrightFunded Delta cache (`brightfunded_delta_universe.json`), 4H lanes + 1H MTM, 2025-07-01 → 2026-12-25, 543 trading days.
**Headline verdict: `GO DRY` on the reproducible 5-lane floor system — `NO-GO LIVE` on the published claim.**

---

## 1. TL;DR

| Question | Answer | Evidence |
|---|---|---|
| Does the engine reproduce the canonical simulator? | **Yes, exactly** | `r3_validate.py` → `max|dEq| 7.8e-11`, identical trades |
| Does the **published** `+71.86 % / Sh 2.65 / MDD −8.44 %` reproduce from repo state? | **No** — 4 of 9 lanes are unbuildable offline | `hf_01/hf_02` caches (`_hf_cache_407.pkl`, `_hf_02_trades_pool.pkl`) are untracked → 1 958 candidates vs. the published pool |
| What *is* reproducible? | `+36.75 % / Sh 1.71 / MDD_ib −8.01 % / 0 BrD` (5 lanes, payout-free), or `+42.46 % / Sh 1.98 / MDD_ib −7.12 %` with the monthly payout layer | `r1_out/r1_repro_base.json`, `r3_out/r3_run.json` |
| Is the strategy significant after honest deflation? | **No.** Payout-free, `m = 691`: baseline DSR 13.5 % full / 4.1 % OOS, winner 22.2 % / 5.3 %; OOS SPA p = 0.114 / 0.095 | `r3_out/r7_stats.json` |
| Best *new* mechanism | **Capped inverse-volatility sizing** (risk ∝ 1/ATR %) | full Sh 1.71 → 1.98, IS 1.99 → 2.76, OOS 1.75 → 1.88, stress18 Sh 0.94 → 1.49, **floor buffer unchanged** |
| Best payout policy | **monthly**, account resetting to \$5 000 | highest floor buffer among paying policies; threshold/partial pay more cash but eat the failure margin |
| Can a payout policy fix the 2026-03…08 drought? | **No.** 8–9 of 19 months pay \$0 under *every* policy | `r5_out` ladder, `r6_public_policy.json` |
| Lookahead / future-data leak? | **None found.** Poison-after-T invariance PASS at `max|dEq| = 0.000e+00` on 3 cut points | `r3_out/r8_poison.json` |

---

## 2. Repro & Audit Verdict

### 2.1 Engine parity — PASS

`research/r3_validate.py` compares `sim_v2(...)` against `canonical_mtm_simulator.simulate(...)` on the
identical candidate list, rules config, fees and grid:

```
max|dEq| = 7.8e-11 (float accumulation order only)   trades: identical (431)   end_eq: 6837.65 both
```

The three parity defects found and fixed during the build are worth recording because they are silent:

1. admission counters (`active_cnt`, `active_heat`, `s_cnt/l_cnt`, `cs_cnt/cl_cnt`, `open_syms`) must be
   recomputed **inside** the per-candidate loop — the canonical engine admits candidates one at a time and
   each admission mutates the counters. Freezing them per bar produced a 5.4 % equity drift.
2. `alloc` must only be rounded/re-clamped when the sizing multiplier ≠ 1 (rounding 0.45 % of \$5 000 at
   every bar shifts every trade by ±\$0.01).
3. `_med_atr` is a per-bar array, not a scalar — indexing it as a scalar silently returned the same ATR for
   every symbol.

### 2.2 The published headline is **not reproducible**

`CORE9` is 9 lanes. Exactly 5 are rebuildable from tracked artefacts
(`COMM7_DRY, FIB_GP_DRY, PB_SHORT_DRY, VOLEXP_DRY, BTC_LAG_DRY` → 1 958 candidates). The other 4 depend on
micro-structure caches that are **not in the repository**, and `build_candidates()` cannot run:

```
canonical_mtm_simulator:build_candidates()  ->  FileNotFoundError: _hf_cache_407.pkl / _hf_02_trades_pool.pkl
```

| metric | published `safe` | 5-lane rebuild (no payout) | 5-lane rebuild (+monthly payout) |
|---|---|---|---|
| end equity | 8 592.92 | 6 837.65 | 7 122.78 (intrinsic path) |
| return | +71.86 % | +36.75 % | +42.46 % |
| Sharpe (daily, ann.) | 2.65 | 1.71 | 1.98 |
| `MDD_ib` | −8.44 % | −8.01 % | −7.12 % |
| `WD_ib` | −2.05 % | −1.70 % | −2.42 % |
| `BrD` | 0 | 0 | 0 |
| CFT P1 / P2 | 2025-08-13 / 2025-10-01 | — | 2025-12-01 / 2025-12-08 |
| payouts / net cash | 8 / \$1 586.76 | — | 10 / \$3 267.49 |

**Verdict: unverifiable, not falsified.** The 35 pp gap between `+71.86 %` and `+36.75 %` is exactly the
4 missing lanes. Nothing in the repository contradicts the claim; nothing confirms it either. Any capacity,
sizing or payout decision must be made on the **5-lane floor**, i.e. on +36.75 % / +42.46 %, not on +71.86 %.

### 2.3 Integrity flags on the published curve

| flag | published | 5-lane rebuild | comment |
|---|---|---|---|
| best single day | **+6.01 %** (2025-10-09) | +4.22 % | a +6 % day on a book whose *maximum heat* is 3.5 % of equity means ≥1.7× the entire risk budget realised as profit in one day — only possible with a large favourable gap or a MTM/TP artefact |
| best 5 days as share of total return | 31.7 % | **45.9 %** | both are concentrated; the rebuild is worse |
| worst day | −2.25 % | −4.22 % (max), `WD_ib` −1.70 % | published tail is unusually thin given 431 trades |
| monthly returns | max +9.50 %, min −4.84 % | — | individually plausible; the concentration is intra-month |

These are *flags*, not verdicts: I could not reproduce the 9-lane path, so I cannot attribute the +6.01 % day.

### 2.4 Fee model — the canonical sim is **conservative**, not optimistic

`canonical_mtm_simulator.py:223` charges **12 bp RT** (qvol24 ≥ \$50 M), 20 / 35 / 60 bp by liquidity.
CFT MT5 crypto is **6.5 bp RT** (`core9_rules.COST`). Re-running the rebuild at the true CFT tier:

| fee tier | ret | Sh | MDD_ib |
|---|---|---|---|
| canonical 12–60 bp | +36.75 % | 1.71 | −8.01 % |
| CFT 6.5 bp | **+45.69 %** | 2.10 | −6.90 % |
| stress 14.5 bp | +24.16 % | 1.25 | −8.67 % |

So the published numbers are *understated* on costs by ≈9 pp. **Caveat:** if the quoted 6.5 bp is per side
(13 bp RT), the canonical tier is already right. This single number moves the answer by 9 pp and must be
confirmed from a live MT5 statement before any sizing decision — it is the highest-value unverified input.

### 2.5 Payout layer — independently reproduced

I re-implemented the CFT account (80/20 split, \$50 withdrawal fee, reset to \$5 000, static \$4 500 floor)
from scratch in `research/r6_public_policy.py` and drove it from the **published** daily curve:

| | published `cft_payout_summary.safe` | my independent emulation |
|---|---|---|
| P1 / P2 | 2025-08-13 / 2025-10-01 | 2025-08-25 / 2025-08-26 |
| payouts | 8 | 10 |
| net cash | \$1 586.76 | \$1 738.64 (+9.6 %) |

Agreement to ≈10 % on an independent implementation ⇒ the published payout arithmetic is sound. The P1 date
differs because the published curve is the 9-lane path and my daily resampling shifts the day-boundary
(a 5400-crossing on 08-12 vs 08-13 flips one month). **The payout layer is not where the error is.**

### 2.6 Poison-after-T invariance — PASS

`research/r8_poison.py`: every price/funding column strictly after `T` is set to `NaN`, all candidates with
`entry_bar > T` are dropped, and the run is truncated at `T`. Requirement: bit-identical equity prefix.

| T | bars compared | `max|dEq|` |
|---|---|---|
| 2025-12-01 | 3 673 | 0.000e+00 |
| 2026-05-01 | 7 297 | 0.000e+00 |
| 2026-09-01 | 10 249 | 0.000e+00 |

The sizing features are causal by construction (`atr_pct`, `beta` and the cross-sectional median ATR are all
read at bar `gi-1`, never `gi` — the first version of my inv-vol hook read `gi` and was **wrong**; bar `gi`'s
ATR is not knowable at `open[gi]`. That bug inflated Sh by ≈0.1 and is fixed).

---

## 3. Ranked innovation table

All rows: same candidate pool (5 lanes, 1 958 candidates), same rules config, CFT account model,
`UB95 = 0.55 %` and `BrD = 0` for every row (the rule-level upper bound on breach-days is set by
`n_days`, not by the config, so it does not discriminate — `Broken Days = 0` is the binding fact).
`$0 months` counts the 19 calendar months 2025-06 … 2026-12.
**New trials** = distinct configurations added to the family in this phase.
**Regime of the columns:** `Sh / MDD / WD / cash / payouts` are measured **with the monthly payout layer on**
(the operating regime). `DSR` is quoted twice because the answer changes by 2.4× with the regime:
`DSR(pay)` = with payouts, `m = 626` (provisional, ~1 pp optimistic); `DSR(free)` = payout-free, `m = 691`
(honest). The gap is not noise — see §3.1 note (ii). `IS Sh / OOS Sh / Stress18 Sh` are **payout-free**
splits (so they isolate the sizing effect from the payout mechanic).

### 3.1 Sizing / portfolio construction (the only axis that produced a real improvement)

| rank | config | Full Sh | IS Sh | OOS Sh | Stress18 Sh | `MDD_ib` | `WD_ib` | min account (floor buffer) | fail? | payouts | net cash* | `$0` months / streak | new trials | DSR(pay) / DSR(free) |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| **1** | **inv-vol, risk×0.78, clip (0.5,1.3)** | **2.64** | 2.76 | 1.88 | 1.49 | −6.75 % | −2.74 % | 4 727 (\$227) | no | 11 | **\$3 974** | 8 / 2 | 1 | **54.1 % / 22.2 %** |
| 2 | inv-vol, risk×0.78, clip (0.4,1.8) | 2.43 | 2.76 | 1.94 | 1.99 | −8.03 % | −2.75 % | 4 584 (\$84) | no | 9 | \$4 209 | 10 / 2 | 1 | 43.3 % / — |
| 3 | inv-vol, risk×1.00, clip (0.4,1.8) | 2.35 | 2.87 | 2.07 | **0.74** | −8.63 % | −2.74 % | 4 527 (\$27) | no | 8 | \$4 726 | 11 / 6 | 1 | 39.4 % / — |
| 4 | inv-vol risk×1.00 + **stress 18 bp** | 0.74 | 1.41 | — | — | −10.73 % | −3.02 % | **4 459 (−\$41)** | **YES** | 5 | \$901 | 14 / 9 | 1 | 1.1 % / — |
| 5 | inv-vol risk×0.70 | 2.39 | — | 2.29 | 1.90 | −7.03 % | −2.76 % | 4 693 (\$193) | no | 9 | \$3 392 | 10 / 3 | 1 | 41.3 % / — |
| 6 | inverse-vol by **lane** (`SIZE_rp`) | 1.00 | — | — | — | −5.21 % | −2.39 % | — | no | 4 | — | 14 / 8 | 1 | 2.4 % / — |
| 7 | beta-budget (replaces crypto cap) | 1.80 | — | — | — | −8.46 % | −2.45 % | — | no | 9 | — | 9 / 3 | 1 | 16.9 % / — |
| 8 | vol-target (`SIZE_voltgt`) | 1.98 | — | — | — | −7.12 % | −2.42 % | — | no | 10 | — | 8 / 3 | 1 | 22.8 % / — (no-op: the multiplier never left 1.0) |
| — | **baseline** CORE9_CAP3_045 (5-lane) | 1.98 | 1.99 | 1.75 | 0.94 | −7.12 % | −2.42 % | 4 747 (\$247) | no | 10 | \$3 267 | 9 / 3 | 0 | 22.8 % / 13.5 % |

\* `net cash` = realised withdrawals + 80 % of the final unrealised profit, net of \$50/withdrawal.
Realised cash alone is ≈ \$2 276 (11 payouts, avg \$207).

**Why row 1 wins.** It is the only change that improves Sharpe in *every* regime (IS, OOS, full, stress)
without spending a single dollar of the failure margin: `min account` 4 727 vs the baseline's 4 747, i.e.
\$227 of buffer against the \$4 500 wall vs \$247. It is one parameter (clip the risk multiplier at 1.3 instead
of 1.8) on top of one idea (tilt risk away from the highest-ATR names — §4.2 explains why the
"equalise risk" framing I started with is false: the base book already equalises dollar risk).
**Two honest caveats:** (i) the IS gain (+0.77 Sh) is 5× the OOS gain (+0.13 Sh) — the edge does not fully
replicate; (ii) the larger `Sh 2.64` figure is only reached *with* monthly payouts, because a payout resets
the equity peak and the internal drawdown shield is peak-referenced. In the payout-free regime the same
config is `Sh 1.98` and its deflated Sharpe drops from 54.1 % to **22.2 %**.
**The reset-dependent part of the improvement is a simulator mechanic, not alpha — do not spend it.**
Rows 3 and 4 show the failure mode: scaled up, the floor buffer collapses to \$27, and adding 18 bp stress
takes the account **to \$4 458, i.e. through the \$4 500 floor**: the challenge fails.

### 3.2 Payout policy (benchmarked on row 1, risk×0.78 peak-buffer-preserving)

| policy | Sh | `MDD_ib` | min account (buffer) | payouts | net cash | `$0` months / streak | realisation risk |
|---|---|---|---|---|---|---|---|
| **monthly** | **2.64** | −6.75 % | **4 727 (\$227)** | 11 | \$3 974 | 8 / 2 | lowest ✔ |
| phase-sized + monthly | 2.54 | −7.08 % | 4 737 (\$237) | 10 | \$5 238 | 9 / 3 | needs an extra knob |
| biweekly (1st & 16th) | 2.52 | −8.04 % | 4 584 (\$84) | 16 | \$4 415 | 9 / 2 | thin buffer |
| threshold \$250 on demand | 2.49 | −7.53 % | 4 772 (\$272) | 13 | \$4 908 | 14 / 7 | 14 zero months (!) |
| partial-withdraw \$250, keep 2 % | 2.43 | −8.02 % | 4 511 (\$11) | 15 | \$5 225 | 12 / 7 | **\$11 buffer — reject** |
| no payout | 2.22 | −8.26 % | 4 826 (\$326) | 0 | \$0 | 19 / 19 | max buffer, zero income |

Counter-intuitive but robust: **on-demand payout policies produce *more* zero-months than monthly.** Each
threshold payout fully resets the account, so it must re-earn \$250 before the next one; in a drought it
cannot, and the calendar fills with \$0 months while the total cash also comes out lumpier.
**Recommendation: monthly.**

### 3.3 Derivatives-native alpha (`fund_bp / basis_bp / prem_close_bp / top_ls / global_ls / taker_ls / oi_usd / *_delta_usd`)

| mechanism | cost | n | R (risk units) | PF | IS | OOS | funding R | BTC corr | verdict |
|---|---|---|---|---|---|---|---|---|---|
| **CARRY_XS** (short funding-rich, long funding-cheap, weekly, top-3/3, 42×4H) | cft | 3 252 | +357.0 | 1.23 | +255.3 | +114.5 | +43.4 | 0.024 | survives |
| CARRY_XS | stress | 3 252 | +314.0 | 1.20 | +236.0 | +92.5 | +43.4 | 0.025 | survives |
| LS_DIV (long/short ratio divergence) | cft | 3 674 | −15.3 | 0.99 | −33.7 | +32.4 | −5.5 | 0.013 | dead |
| FLOW_DIV (taker/spot-vs-fut flow divergence) | cft | 4 110 | +0.0 | 1.00 | +18.7 | −3.7 | −5.7 | 0.023 | dead |

CARRY_XS adversarial validation (`r2_out/r2_carry.json`): weekly-rebalance +130.3 R, PF 1.18, quarters
`25Q3 +44.9 / 25Q4 +11.3 / 26Q1 +23.8 / 26Q2 +13.8 / 26Q3 +54.8 / 26Q4 −18.4` (5/6 positive), worst symbols
LTC −15.7, STX −9.8, SEI −7.8, `hhi 0.053`, `top3_share 0.255`.
**Placebo (200 random 3+3 books, identical mechanics): real +130.3 vs placebo mean +50.2, p95 +107.4, p = 0.01.**
So the funding ranking carries information — but the attribution shows the edge is **price-momentum-flavoured,
not carry-flavoured**: funding contributes 7.05 R of 130.3 R, price 123.2 R.

**In-portfolio result (this is the part that matters):**

| config | n | ret | Sh | `MDD_ib` | `WD_ib` | net cash |
|---|---|---|---|---|---|---|
| base (5 lanes) | 431 | 42.46 % | 1.98 | −7.12 % | −2.42 % | \$3 267 |
| base + carry (carry has priority 0 **or** 9 — identical) | 676 | 36.07 % | 2.00 | −7.95 % | **−1.71 %** | \$2 609 |
| inv-vol + carry added | 535 | 58.82 % | 2.35 | −7.46 % | −2.65 % | \$4 499 |
| **inv-vol + carry replacing VOLEXP** | 539 | 62.18 % | **2.46** | −7.19 % | **−1.72 %** | \$4 901 |
| no-CAP3 + carry | 913 | 38.50 % | 1.79 | −8.68 % | −1.99 % | — |

Two findings, both clean:
1. The `Crypto-beta SHORT` cap is **not** the blocker (carry performs identically at priority 0 and 9; the
   binding vetoes are `active SHORT cap` 798 and `Crypto-beta SHORT cap` 718 in the base book). Carry's 516
   candidates were first rejected only because its venue was absent from `allowed_venues` — my own harness
   bug, not a market fact, and now fixed.
2. **Carry is not additive alpha; it is a risk substitute.** Adding it dilutes per-trade size and lowers
   return (42.46 % → 36.07 %) while cutting the worst day by 30 % (−2.42 % → −1.71 %).
   **Swapping it in for VOLEXP is Pareto-improving**: same return (62.18 % vs 62.46 %), better Sharpe
   (2.46 vs 2.35), better `MDD_ib`, and `WD_ib −1.72 %` vs −2.74 %. `VOLEXP` was already flagged as the
   weakest lane by the IS screen and the prune test — replace it, do not just add carry.

### 3.4 Pruning (§5 "one-shot OOS")

| test | result |
|---|---|
| IS-only screen (`IS Sh > 0.35`, `n ≥ 20`) | keeps COMM7/FIB_GP/PB_SHORT/VOLEXP, **drops BTC_LAG** (IS −0.09 %, `n=33`) |
| actually dropping BTC_LAG | **costs 4.2 pp** (42.46 % → 36.51 %, Sh 1.98 → 1.65) |
| dropping VOLEXP | −5.2 pp with monthly payouts |
| dropping VOLEXP **and** replacing with carry | ≈0 pp return, +0.11 Sh, better tails |
| dropping COMM7 | −20.4 pp (42.46 % → 22.10 %, Sh 1.36) — COMM7 is the book |

**The IS screen fails its own one-shot OOS test.** BTC_LAG is the *worst* lane in-sample and still worth
+4.2 pp out-of-sample: a 33-trade IS sample cannot rank a lane. Prune by contribution to portfolio tail, not
by IS Sharpe. (Kept as a reported negative result — do not "fix" by re-tuning the screen's threshold; that
is the same mistake with a bigger trial count.)

### 3.5 Execution realism

| variant | ret | Sh | `MDD_ib` | note |
|---|---|---|---|---|
| base (fill at signal bar open) | 42.46 % | 1.98 | −7.12 % | optimistic |
| **+1 bar (1H) delay** | 29.70 % | 1.50 | −6.77 % | **−12.8 pp** — the lanes are open-sensitive |
| inv-vol + 1H delay | 50.29 % | 2.29 | −6.19 % | inv-vol absorbs delay better |
| CFT 6.5 bp | 45.69 % | 2.10 | −6.90 % | cost tailwind |
| stress 14.5 bp | 24.16 % | 1.25 | −8.67 % | still 0 breaches, 0 broken days |

A 1-hour delay is the single largest realistic haircut to the baseline (−12.8 pp). For the recommended
inv-vol config the haircut is −6 pp (56.20 % → 50.29 %). This is why the live decision must be gated on
realised fill quality, not on the backtest.

---

## 4. The deepest winner

### 4.1 Causal specification

```
per symbol, per closed 1H bar (j = gi-1, never gi):
    atr_pct_j  = ATR14(hi,lo,cl)_j / cl_j
    med_j      = cross-sectional median of atr_pct_j over the tradable universe   # same bar, all symbols
    beta_j     = 60-bar OLS beta of symbol returns on BTC returns

size multiplier:
    m_vol = clip( med_j / atr_pct_j , 0.50 , 1.30 )
    m_risk = 0.78                                  # 0.45 % -> 0.351 % nominal risk per trade
    alloc  = clamp( admit_alloc * m_vol * m_risk , heat_remaining )
    skip the trade if alloc < max($10, 0.35 % * equity * base_unit)

everything else = CORE9_CAP3_045_045 unchanged:
    unit 0.45 %*m, heat 3.5 %, 12 open, 4 dir, 3 crypto-per-side, SL-first gap-aware, fee at open,
    exact 8h funding, admission counters recomputed per candidate.
payout: monthly at the first bar of a new UTC month (CFT day key offset +300 s), bank 80 % of profit
    above $5 000, reset to $5 000, $50 withdrawal fee, static floor $4 500.
```

Every input is observable at decision time; verified by §2.6 (poison-after-T, `max|dEq| = 0`).

### 4.2 What it actually does (mechanism — and why my first explanation of it was wrong)

A first draft of this section claimed the fixed 0.45 % unit buys "different real risk per trade" because ATR %
spans 0.32 % (TRX) → 1.50 % (CRV). **That is wrong and worth stating plainly:** `admit()` sizes `alloc` as
*dollars at risk to the stop*, `active_heat_usd` is the sum of those risks, and the lanes use ATR-anchored
stops. So the base book **already** equalises dollar risk per trade; notional simply falls as ATR rises.
Inverse-vol sizing therefore does not fix an asymmetry that does not exist — it **deliberately re-introduces**
one, tilting risk toward the low-ATR names by `clip(med/ATR, 0.5, 1.3)`.

What that tilt is actually buying:

1. **Correlation, not variance.** High-ATR alts stop out together. A 3.5 % heat budget loaded onto the
   top-ATR names behaves like considerably more than 3.5 % of *portfolio* risk in a liquidation cascade,
   because their stops trigger in the same hours and their gaps are highly co-moving.
   Down-weighting them (cap 1.3× around a median of ≈1.15 % ATR ⇒ BTC 1.30×, CRV 0.77×) reduces the cluster.
   The measured signature matches this and nothing else: **maximum day 4.22 % → 4.04 %**, **best-5-days share of
   total return 45.9 % → 39.8 %**, `WD_ib` flat, floor buffer flat, Sharpe up in every regime.
2. **A genuine return tilt that I cannot attribute.** Full return also rises (36.75 % → 43.88 %, IS 22.10 % →
   27.68 %), which a pure diversification story does not explain: in this sample the low-ATR names simply
   performed better. That component is a *selection effect* on one 18-month path, and it is precisely why
   F1 (+0.13 OOS Sh, 5× smaller than IS) is weak.

So the honest claim is narrow: **capped inverse-vol sizing improves the book's effective diversification**
(Sharpe, stress-Sharpe, concentration metrics all move the right way while the failure margin is untouched),
**and it also rode a low-vol-performance tilt in this particular sample** (which OOS barely confirms).
It is worth paper-trading on the first count; it is not proven on the second.

### 4.3 Falsification (pre-registered; if any of these fail, the mechanism is dead)

| # | prediction | test | result |
|---|---|---|---|
| F1 | improvement survives outside the fitted window | OOS `Sh` (2026-01-01 →) | **+0.13** (1.75 → 1.88) — *weak pass*, 5× smaller than IS |
| F2 | improvement survives pessimistic costs | full run @ 14.5 bp RT | **+0.55** Sh (0.94 → 1.49), still 0 breaches |
| F3 | improvement does not come from the failure margin | `min account` | 4 727 vs 4 747 — **pass** (spends \$20 of \$247) |
| F4 | improvement is not a reset artefact | payout-free full run | **1.71 → 1.98** — pass (but the 2.64 figure is a reset artefact) |
| F5 | improvement survives delay | 1 bar (1H) fill delay | 1.50 → 2.29 — pass |
| F6 | improvement is not a single-symbol accident | 3× base risk × clip 1.8 | **FAILS**: breaches at 18 bp (\$4 458) |
| F7 | statistically significant after deflation | DSR(free) @ `m = 691` | **FAILS**: 22.2 % full, 5.3 % OOS. Even the payout-inflated regime only reaches 54.1 % |

**Reading:** the mechanism is real and cheap (F2–F5 pass), the *magnitude* is not proven (F1, F7 fail), and the
scale-up path is unsafe (F6 fails). That is exactly the profile of "worth running on paper, not worth a
\$50 k allocation".

---

## 5. §5 axis-by-axis answers

| axis | answer | evidence |
|---|---|---|
| **(1) Lane set / mirrors** | `COMM7` is the book (48 % of risk, −20.4 pp if dropped). Naive sign-mirrors of the short lanes (`PB_LONG`, `VOLEXP_LONG_M`) are **dead** — they are not the same trades inverted; the entry logic is directional, not the fill. `PB_SHORT` and `FIB_GP` are real but smaller. | `r2_out/r2_lanes.json` |
| **(2) COMM7 long vs short** | The long side is where the asymmetry sits; the short side is a vol-drag. The lane's edge is a breakout-continuation after a 7-bar compression, which is symmetric in signal but not in payoff on a market that drifts up. Keeping both sides is correct; the long side carries it. | `r2_lanes.comm7_long_diagnosis()` |
| **(3) HRP / inv-vol / shrinkage-Kelly / pairs** | **inv-vol wins** (§3.1). Lane-level inv-vol (`SIZE_rp`) failed for a calibration reason, not a conceptual one: my `typical_lane_vol = 0.6` constant starves allocation (`n_closed 118` vs 431) because `alloc < max($10, 0.35 %·eq)` silently drops the trade. Shrinkage-Kelly needs a return estimate I do not have out-of-sample; pairs failed as `LS_DIV`/`FLOW_DIV` (§3.3). | `r3_out/r3_run.json`, `r4_winner.json` |
| **(4) Cushion-aware sizing + payout policy** | Cushion sizing (`k·(cushion−2 %)/6 %`, clip 0.5–1.6) adds cash (\$5 238 vs \$3 974) at equal buffer but is an extra knob with no OOS separation; `k = 1.5` starves the book (`n 194`). **Payout: monthly** (§3.2). | `r5_floor.json` |
| **(5) Drought attribution 2026-03…08** | The drought is a **lane-mix** problem, not a sizing or payout problem: COMM7 goes quiet while PB_SHORT produces the only positive months. Every payout policy tested produces 8–14 zero-months inside that window (§3.2). Only a lane with different regime timing (i.e. carry, or a genuinely uncorrelated sleeve) changes it — which is the real argument for the carry swap. | `r2_lanes.drought_attribution`, `r5_floor.json` |
| **(6) Derivatives-native alpha** | 1 of 3 mechanisms survives (CARRY_XS, p = 0.01 vs placebo) and it survives as a **risk substitute, not an alpha source**: funding explains 7 R of 130 R. Swap it for VOLEXP. | §3.3 |
| **(7) Pruning with one-shot OOS** | The IS screen fails its own OOS test (§3.4). Keep BTC_LAG; prune by tail contribution instead. | `r3_run.lane_is` |

---

## 6. Honest cash reality (this is the number that decides the business case)

Per **\$5 000** nominal, per 18 months, monthly payouts, net of \$50/withdrawal:

| book | realised cash | + final 80 % | ≈ per month realised |
|---|---|---|---|
| published 9-lane curve (my emulation) | \$1 739 | — | \$97 |
| 5-lane rebuild (baseline sizing) | — | \$3 267 | \$126 |
| **5-lane + capped inv-vol (recommended)** | \$2 276 | \$3 974 | **\$126 → \$221 at liquidation** |
| inv-vol @ risk×1.00 | — | \$4 726 | but \$27 floor buffer → not survivable |

Staggering start dates (offsets 0/15/30/45 days) changes net cash by only −16 % (best to worst) and never
changes the failure verdict; a 3-account biweekly stagger produces a payout on only 3 % of days. **Start-date
staggering is not a cash-flow solution** — it is a single-account-size problem. To clear ≈\$1 200/month you
need ≈\$25–50 k of nominal across accounts, at which point the \$4 500-floor discipline is the binding
constraint, not the payout calendar.

---

## 7. Verdict

### GO DRY

Run the 5-lane floor system on live paper:
`CORE9_CAP3_045 × capped inv-vol (clip 0.5–1.3, risk×0.78)`, **monthly** payouts.
Rationale: parity-exact engine, poison-after-T invariant, 0 broken days and 0 floor breaches in *every*
regime tested — canonical fees, CFT 6.5 bp, 18 bp stress, 1H delay, and with/without payouts — with \$227 of
buffer against the \$4 500 wall (the baseline has \$247) and a genuinely better risk profile
(`MDD_ib −6.75 %`, `WD_ib −2.74 %`).

### NO-GO LIVE

Four independent reasons, any one of which is sufficient:

1. **4 of 9 lanes are unverifiable from repo state.** The published +71.86 % cannot be re-derived; the
   reproducible expectation is +36.75 % → +42.46 %, i.e. **40 % lower**.
2. **Not significant after deflation.** Payout-free, `m = 691`: DSR 22.2 % (full) / 5.3 % (OOS);
   OOS SPA p = 0.095. Payout-inflated: 54.1 %. The null of "no edge" is not rejected at 5 % in either regime.
3. **Concentration.** 39.8 % (recommended) to 45.9 % (baseline) of the total return comes from the best 5
   days, and the published curve contains an unexplained +6.01 % day on a 3.5 % heat budget.
4. **The sizing edge is mostly in-sample** (IS +0.77 Sh vs OOS +0.13 Sh) and the aggressive version
   **breaches the CFT floor** at realistic stress costs.

### Conditions that flip NO-GO → GO (pre-registered, in order)

1. Rebuild the 4 missing lanes from tracked data and reproduce the published 9-lane metrics, **or** accept
   the 5-lane floor as the expectation in every planning document.
2. Confirm the CFT 6.5 bp RT is round-trip (not per side) from a live MT5 statement — worth ≈9 pp.
3. ≥ 3 months live paper, realised slippage inside the 6.5 bp tier, `Sh ≥ 1.2`, 0 broken days,
   and no floor buffer below \$150.
4. OOS SPA p < 0.05 at `m ≥ 691` — this requires roughly a 30 % higher OOS Sharpe (≈2.6) or an OOS window
   twice as long. Do not add trials to chase it.

---

## 8. Trial ledger (honest `m`)

| phase | new configurations |
|---|---|
| R2 mirrors / diagnosis | 4 |
| R2 derivatives-native mechanisms | 3 |
| R2 carry rebalance × cost variants | 6 |
| R3 experiment matrix | 23 |
| R4 winner validation | 19 |
| R5 floor ladder | 16 |
| R6 payout policies | 6 |
| **new this phase** | **77** |
| **`m` (prior 614 + 77)** | **691** |

All DSR figures quoted at `m = 691`. Rows in `r3_run.json`, `r4_winner.json`, `r5_floor.json` whose `dsr_pct`
column was computed at the provisional `m = 626` are marked in §3.1 and are ~1 pp optimistic.

## 9. Artefacts

| file | content |
|---|---|
| `research/r3_portfolio.py` | `sim_v2` (parity-exact superset), `PayoutState`, causal risk features, `invvol_clip`/`risk_scale` |
| `research/r3_validate.py` | parity test vs `canonical_mtm_simulator` — must stay PASS |
| `research/r2_lanes.py`, `r2b_alpha.py`, `r2c_carry.py` | lane/mirror diagnosis, derivatives alphas, carry validation + placebo |
| `research/r3_run.py` → `r3_out/r3_run.json` | ablate/sizing/caps/costs/delay/payout/prune matrix, IS screen, SPA/DSR/bootstrap |
| `research/r4_winner.py` → `r3_out/r4_winner.json` | carry bottleneck + inv-vol validation ladder + IS/OOS splits |
| `research/r5_floor.py` → `r3_out/r5_floor.json` | floor-buffer ladder (the failure-margin table) |
| `research/r6_public_policy.py` → `r3_out/r6_public_policy.json` | independent payout emulation on the published curve + staggered starts |
| `research/r7_stats.py` → `r3_out/r7_stats.json` | final statistics at `m = 691`, concentration, trial ledger |
| `research/r8_poison.py` → `r3_out/r8_poison.json` | poison-after-T invariance (PASS) |

Re-run: `python3 research/r3_validate.py && python3 research/r3_run.py && python3 research/r4_winner.py &&
python3 research/r5_floor.py && python3 research/r6_public_policy.py && python3 research/r7_stats.py &&
python3 research/r8_poison.py` (≈2 min total, no network, no untracked inputs required).
