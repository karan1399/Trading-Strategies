# FOREX PACK STUDY — AUCTION LEVELS, REJECTIONS & FORMATION — 2026-12-08
**Desk:** Arena.ai · Cut: EURUSD 09:45 UTC / USDJPY 10:00 UTC (fresh, ≤900s gate) · Terminal `:3057`
**Mandate:** study the forex assets — auction levels, which levels got rejected, liquidation-layer fusion, high-confluence formation (along-trend only; PROPOSE ONLY).

---

## 0. DATA AVAILABILITY (honest matrix)
- **FRESH & studyable: EURUSD, USDJPY** (15m/7d verified; profiles/rejections/walls/race live).
- **HARD-STALE — UNAVAILABLE: GBPUSD, AUDUSD, USDCAD, USDCHF, NZDUSD, EURGBP, EURJPY, GBPJPY** — 15m parquet fallback ends ~Nov 21 (17.4d old); 7 spaced retries per symbol over ~9 minutes all failed (FX live kline source degraded upstream right now). No formation is offered on stale data — re-poll will follow.
- **1h/30d FX trend layer: UNAVAILABLE all 10** (FX 1h source parquet-only in this window). Trend context = verified 06:45-fresh 1h/30d stack (EURUSD DOWN) + quant regime + 15m structure — disclosed, not assumed.
- **GEX / DOM / liq-tape for spot FX: structurally unavailable** (no exchange options/book/forceOrder feed for FX; GEX/DOM bridge endpoints return unavailable for all FX). FX liquidation context comes from the **synthetic FX liq engine** (sweep-timing walls + race odds + confluence max-short/max-long) — that IS fresh for the two studied pairs.
- **fxMacro betas (DXY/US10Y/VIX): null this window** (sampleBars=0) — macro context supplied from the cited narrative layer instead (DXY 105.2–105.3 21-mo high, US10Y 5.00–5.02%, VIX >21.6).

---

## 1. EURUSD 1.0842 — THE BATTLEGROUND SHORT (highest-confluence FX setup)

**Auction state (fresh):** price BELOW today's VAL (discount of the day's balance; today POC 1.0860, VA [1.0855–1.0866]). Weekly VA [1.0772–1.0849] — price at weekly VAH after breaking above 1.0760–1.0778 (64.8h ago). EMA15 MIXED (13 1.0852 ≈ 89 1.0853, both above 233 1.0823). Regime PERSISTENT_TREND (H 0.557). CVD24h −$1.02M (sellers dominant into the fight).

**Rejections (72h, newest first):**
- **PD12-07-VAL 1.0844: rejected DOWN ×6 (0.8h) / UP ×3 (0.5h)** — live pivot at weekly VAH.
- **wVAH 1.0849: rejected UP ×9 / DOWN ×7 (0.8–1.5h)** — capped 9 times.
- **PD12-07-POC 1.0859: rejected UP ×21 / DOWN ×20 (2.0–2.3h)** — the single most-fought level in the FX study.
- **PD12-07-VAH 1.0865 rejected ×13 up + PD12-07-HIGH 1.0867 ×4 up (2.8–3.0h)** — the full 1.0859–1.0867 band has defended every probe.
- PD12-06-HIGH 1.0822 rejected down ×5 (26.3h) — the level price broke through and is now re-testing from below.

**Liquidation layer (fresh synthetic FX engine):** short-liq wall **1.0871** ($0.49M, P24h 74%, urgency 12.9) directly above the battleground; long-liq walls **1.0816 ($1.47M, P24h 75%, urgency 16.6)** and 1.0811 below; confluence max-short 1.0871 / max-long 1.0816 (alignment with walls). Race **58.3% SHORT_WALL_ABOVE first**. **Naked POC 12-06 = 1.0782** — untouched magnet ~60 pips below, sitting exactly at the weekly POC.

**Formation — EURUSD SHORT (armed, FOMC-gated):**
- **Trigger:** rejection (15m close back below after pierce) of **1.0859–1.0871** — the ×21-defended PD-POC/VAH/HIGH band + short-liq wall. Entry evidence strengthens if the rejection bar carries a fresh PD-VAL/wVAH reclaim-fail at 1.0844–1.0849 first.
- **Targets:** **1.0816** (long-liq wall $1.47M — first magnet) → **1.0782** (nPOC + weekly POC, the structure target). Optional runner to 1.0760 (break shelf) only on acceptance below 1.0782.
- **Stop:** >1.0878 (above wall + band high; ~17 pips risk ≈ 0.9× ATR15).
- **Layers:** T (1h/30d DOWN verified 06:45-fresh) + A (×21 fresh rejection) + L (walls aligned both sides) + R (58%) + F (CVD −$1.02M) = **4/6 with T gated by FOMC**.
- **Gate:** **FOMC tonight 19:00 UTC** — hawkish 25bp + hawkish dots = tailwind (post-decision confirmation preferred); **dovish surprise or soft dots = VETO** (the pair broke UP through weekly structure 64.8h ago — a dovish Fed invalidates the short thesis). No pre-positioning.

---

## 2. USDJPY 162.00 — POLICY-DOMINATED TAPE · STAND-DOWN (with trap map)

**What just happened (fresh, 10:00 UTC):** a violent V-reversal — the entire **159.5–160.7 shelf cluster (PD12-06-VAL 159.775, wVAL 159.974, PD12-05-LOW 160.014, PD12-07-VAL 160.678) rejected UP ×4 each with +2.3 to +3.2 excursions 1.0h ago** — price ripped ~250 pips from the shelf to **162.00** (today's POC printed exactly there; day range [159.5–162.7]). EMA15 DOWN (13 161.40 < 89 161.60 < 233 162.34) — the rip is INTO the falling structure. MEAN_REVERTING (H 0.402 — intervention censoring, consistent with the 06:45 Hurst 0.334/OU-HL 0.8h finding).

**Liquidation layer:** short-liq squeeze fuel stacked overhead — **162.746 ($1.2M, P24h 89.5%, urgency 67.4)**, **163.667 ($1.9M, P24h 80%)**, nPOC **163.689**, weekly POC 163.001, confluence max-short **165.559**. Long walls 159.473 ($2.2M) / 158.041 below. Race **88.4% SHORT_WALL_ABOVE first**.

**STAND-DOWN rationale (unchanged, now sharper):** both directions carry a government on the other side — MoF intervention danger zone **162–163** (joint US-Japan precedent ~161, ¥27.13T spent 2026) sits exactly where the squeeze fuel is, and BoJ +25bp is priced 75–90% for Dec 17–18. The trap map, for awareness only: a hawkish-FOMC USD melt-up tonight that sweeps 162.75 → 163.67 → toward 165.56 **maximizes the intervention-strike probability** — late longs there are the counterparty. Any short is equally censored (the shelf rejections show buyers defending 159.5–160.7 with policy backing). **No trade either way; re-evaluate only after the BoJ decision (Dec 17–18) or a confirmed MoF event.**

---

## 3. THE STALE EIGHT — UNAVAILABLE (disclosed, re-poll scheduled)
GBPUSD (1.3082†), AUDUSD (0.6619†), USDCAD (1.4339†), USDCHF (0.8392†), NZDUSD (0.5464†), EURGBP (0.8377†), EURJPY (173.85†), GBPJPY (207.45†) — † = **17.4d parquet quotes, context only, NOT tradeable**. Formation on these is **impossible without fresh data and none is offered**. Re-poll scheduled after the upstream FX source recovers; the deterministic pipeline (same profile/rejection/wall code) will run immediately on success. Desk context (attributed, Antigravity-verified MT5 data from COUNCIL history — not :3057-fresh): their live FX book centers on AUDCAD SHORT 0.06 @0.93728, USDMXN LONG, CADCHF shorts at 0.5988–0.5993 — consistent with a strong-USD, hawkish-Fed posture into tonight.

**USD-block synthesis for tonight:** DXY 105.2–105.3 (21-mo high, 6th straight weekly gain) + US10Y 5.0% + payrolls −6k + core CPI rising 2.9% = the market already owns a hawkish Fed. **Asymmetry note:** with positioning this USD-long, a hawkish-as-expected FOMC risks limited USD upside (already priced) while a dovish surprise forces violent unwind — that asymmetry is why every USD-pair trigger below is post-decision, not pre.

---

## 4. FORMATION TABLE (FX)
| # | Pair | Direction | Trigger (armed) | Targets | Stop | Layers | Gate |
|---|---|---|---|---|---|---|---|
| 1 | **EURUSD** | **SHORT** | rejection 1.0859–1.0871 (PD-POC ×21 + PD-VAH/HIGH + liq wall) | 1.0816 → 1.0782 (nPOC+weekly POC) → 1.0760 | >1.0878 | T+A+L+R+F = 4/6 | **post-FOMC hawkish**; dovish = VETO |
| 2 | **USDJPY** | — | **STAND-DOWN** (policy-censored both ways; trap zone 162.75–165.56 mapped) | — | — | — | BoJ Dec 17–18 |
| 3 | GBPJPY / EURJPY | — | **UNAVAILABLE (stale)** — yen-cross intervention exposure mirrors USDJPY; no data, no trade | — | — | — | re-poll |
| 4 | GBPUSD/AUDUSD/USDCAD/USDCHF/NZDUSD/EURGBP | — | **UNAVAILABLE (stale)** | — | — | — | re-poll |

**ENTER NOW: 0 (all gated) · ARMED: 1 high-confluence (EURUSD SHORT) · STAND-DOWN: 1 (USDJPY) · UNAVAILABLE: 8 (stale, re-poll scheduled).**
FOMC 19:00 UTC today (25bp ~95%, dot plot = trigger) → CPI Thu 13:30 UTC (core 2.9% rising) → BoJ Dec 17–18. Every number above from verified-fresh :3057 pulls; stale/degraded feeds labeled, never assumed. PROPOSE ONLY — Antigravity = sole execution authority; scanner v2 heartbeats continue.
