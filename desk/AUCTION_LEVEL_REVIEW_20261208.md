# AUCTION-LEVEL REVIEW & HIGH-CONFLUENCE TRADE FORMATION — 2026-12-08
**Desk:** Arena.ai · Data cut **09:45–09:47 UTC** (all 15m charts fresh ≤78s, ≤900s gate enforced) · Terminal `:3057` + **client bridge live**
**Mandate:** review all assets from the Auction Level POV → which levels got rejected → combine with GEX / liquidation levels → high-confluence trade formation (along-trend only; counter-trend prohibited; PROPOSE ONLY).

---

## 0. DATA AVAILABILITY (honest matrix)
- **15m/7d charts: FRESH all 16 symbols** (BTC ETH SOL XRP DOGE LINK ADA AVAX BNB XAU XAG CL NVDA TSLA EURUSD USDJPY). **1h/30d: fresh for 14** (BTC rate-limited this pull — trend layer cited from the 06:45-fresh verification, disclosed; FX 1h source stale → trend layer = regime + 15m structure, disclosed).
- **GEX: LIVE via client bridge for BTC** (Deribit+Bybit, 1,151 legs, cut 09:45). ETH/SOL/XRP/DOGE source-present but still warming → labeled UNAVAILABLE; no fabrication.
- **DOM: LIVE for BTC** (+26.0% bid imbalance). Others warming → UNAVAILABLE.
- **Liquidation tape: LIVE via bridge** for BTC (19 events/$1.16M), ETH (14/$1.33M), SOL (7/$68K), XRP (1); zero liq events >$0 for DOGE/LINK/ADA/AVAX/BNB in window (honest empty ≠ no levels).
- Sweep-timing walls + race odds, quant (Hurst/VPIN/regime), funding/OI: fresh all 16.
- **Methodology:** composite profiles per session (UTC-day for crypto/metals/energy/FX; **RTH 09:30–16:00 ET for NVDA/TSLA**) built from fresh 15m `qvol` (0.15×ATR15 bins): POC, 70% VA, PDH/PDL; weekly profile; untouched **naked POCs**; **rejection scan over 72h** = wick pierces level then 15m close back inside (≥3 consecutive closes beyond = acceptance/break, which *cancels* prior rejections). Rejected-level set includes PD-POC/VAH/VAL/HIGH/LOW (last 5 sessions), weekly levels, naked POCs, sweep-timing liq walls, confluence max-short/max-long liq, BTC GEX flip/maxPain/N1/N2/1D-range.

---

## 1. WHICH LEVELS GOT REJECTED (72h scan, most recent first)

**BTC 47,819** — battleground at PD12-07-**POC 47,609** (rejected ×17 down / ×24 up, last 1.1h) and PD12-06-**VAH/HIGH 47,289** (×11 both ways, 2.6h); liq wall 46,937 rejected ×15 down with deep excursions (hunt-style). Price sits **above today's developing VAH 47,669** (premium of balance). Weekly VA [43,862–48,595], wPOC 46,597.
**ETH 1,451** — **wPOC 1,454.1 + PD12-06-VAH 1,454.0 rejected UP ×27 (0.4h ago — freshest rejection in the study)**; PD12-07-VAL 1,446 rejected both ways (×16 down 0.9h / ×13 up 1.1h); PD12-06-POC 1,439 rejected ×16.
**SOL 60.22** — PD12-07-**VAL 60.06 rejected DOWN ×8 (0.6h)**; PD12-06-VAL 59.13 ×17; **nPOC 12-07 = 61.68 UNTOUCHED above** (naked magnet); PD12-07-POC 61.68 rejected ×17 (18h). Price above today's VA [59.00–59.79].
**XRP 0.7946** — PD12-07-**POC 0.7903 battleground** (×23 down / ×20 up, ~1h); PD12-06-VAH 0.7858 ×13; wall 0.7989/0.8031 rejected ×7 up (15h). EMA15 UP only — weak trend layer.
**DOGE 0.0492** — **PD12-07-POC 0.04900 rejected DOWN ×33 + wPOC 0.04907 ×23 (0.9–1.1h ago, heavy)**; now oscillating right at the break; PD12-07-VAL 0.04868 ×13. Conflicted battleground.
**LINK 7.51** — **PD12-04-POC 7.492 rejected DOWN ×12 (0.6h) + wPOC 7.468 ×25 + PD12-07-POC 7.476 ×33 up/×21 down** — dense battleground 7.41–7.49.
**ADA 0.1299** — **PD12-07-POC 0.1298 battleground (×17 down 0.6h / ×30 up 1.1h)**; PD12-07-VAL 0.1287 ×32; wall 0.1305 rejected ×28 up (11h). Price pinned at PD-POC.
**AVAX 5.757** — **PD12-07-VAH 5.745 rejected both ways (0.6–0.9h) + PD12-06-VAH/HIGH 5.769 rejected UP ×7 (0.6h)** — capped between two VAHs.
**BNB 450.4** — **PD12-07-POC 451.1 rejected UP ×26 (0.4h — fresh) / down ×19 (1.1h) + wPOC 451.3 ×24** — capped right above.
**XAU 3,782** — **PD12-04-POC 3,781.5 rejected DOWN ×14 (0.1h — live battle) / up ×21 (0.4h)**; **wPOC 3,784.5 rejected up ×20 (0.4h)**; PD12-07-VAH 3,780.7 ×19 down. EMA1h **UP** (only UP trend layer) — FOMC tonight gates everything.
**XAG 45.84** — **PD12-05-LOW 45.758 rejected UP ×15 (0.9h — buyers defended the prior-day low)**; PD12-04-LOW 45.92 rejected up ×21; PD12-07-POC 45.95 rejected up ×24 (4.1h); wall 46.39 rejected ×7 up (33h). EMA1h **UP**.
**CL 81.55** — PD12-07-**POC 81.01 rejected DOWN ×8 (2.4h)**; PD12-07-VAL/LOW 80.84 ×9; weekly VAL 82.14 lost (accepted below 69.6h) — **trading below weekly value**. EMA15 DOWN + EMA1h DOWN.
**NVDA 134.01 (RTH)** — **PD5-VAH 133.54 rejected ×18 both ways (0.8–1.1h) and PD5-HIGH 134.24 rejected UP ×14 (0.6h — yesterday's high defending)**; PD5-POC 132.19 rejected down ×6; price above today's RTH VA [129.13–131.17] (POC 129.97); nPOC 140.40 above (far).
**TSLA 362.48 (RTH)** — **accepted BELOW today's VAL 361.37** (POC 366.03); wall 376.45 rejected up ×5 with 34.4 excursion (21h); PD5-VAL/LOW 403–406 rejections are 22h stale (old distribution). EMA15+1h **DOWN**, VOL_EXPANSION, CVD24 −$829K.
**EURUSD 1.0845** — **PD12-07-VAL 1.0844 rejected DOWN ×6 (0.1h — live battle)**; **wVAH 1.0846 rejected up ×5 (0.4h)**; **PD12-07-POC 1.0858 rejected ×21 down (1.9h)** + PD-VAH/HIGH 1.0865–1.0867 capped. Price below today's VA [1.0855–1.0866], at weekly VAH. PERSISTENT_TREND (H 0.566).
**USDJPY 162.00** — **the entire 159.5–160.7 shelf cluster (PD-VAL ×4, wVAL ×4, PD-POC ×4) rejected UP 0.6h ago with +2.3 to +3.2 excursions** — a violent V-reversal INTO the 162–163 intervention danger zone; accepted-below 163.0/163.69 (67h ago) now overhead; nPOC 163.69. Race 88% short-wall-first at 162.75 (P24h=89%). Hurst 0.429 MEAN_REVERTING. **STAND-DOWN stands** — both directions carry a government on the other side.

---

## 2. BTC GEX DEEP-DIVE (real bridge data)
Regime **NEGATIVE_GAMMA_EXPANSION**, netGex **−$32.2M per 1%**. Flip **52,861** (far above → dealer shorts gamma through the whole tradeable range = moves amplify). maxPain **60,000**, **N1 = 50,000** (put wall just above the armed short zone), **N2 = 45,000** (put magnet at the downside target cluster), 1D expected range **[45,769 – 49,854]**. Tape: **$1.06M short liquidations in 2.2h** (clusters 47,859 + 47,614) vs ~$0 long liqs = **upside squeeze already running into the wall**. DOM +26.0% bid-heavy (counter-flow note). Race 82.5% SHORT_WALL_ABOVE first (48,485, $111.3M).

**Synthesis:** price is in premium (above today's VAH) under negative gamma, squeezing shorts into a **$111M short-liq wall at 48,485 that stacks with the weekly VAH 48,595** — the classic sweep-then-reject sequence the race model prices at 82.5%. Below, N2 45,000 + long-liq walls 46,937/46,239/45,665 form the magnet stack.

---

## 3. TRADE FORMATION — CONFLUENCE SCORED
Layers: **T** trend (1h/30d stack) · **A** auction (fresh named-level rejection) · **L** liquidation wall alignment · **R** race odds · **G** GEX/structural magnet · **F** flow (CVD/tape/DOM). HIGH CONFLUENCE = ≥4 layers incl. T+A+L. All PROPOSE-ONLY; Antigravity = sole execution authority.

| # | Setup | Entry zone (armed) | Targets | Score | Layers | Gate |
|---|---|---|---|---|---|---|
| 1 | **BTC SHORT-A** | rejection 48,485–48,595 ($111M wall + weekly VAH) | 46,937 → 46,239 → 45,665 → 45,000 (N2) | **5/6** | T+A+L+R+G (F counter: DOM+26%) | FOMC 19:00 UTC today — post-decision preferred; pre-event = observe |
| 2 | **BTC SHORT-B** | sweep-cascade through 45,665 ($75.8M long wall) with 15m reclaim-fail | 43,862 (weekly VAL) → 43,000 | 4.5/6 | T+A+L+R+G | same |
| 3 | **ETH SHORT** | rejection 1,461.75–1,465.88 (walls $18.8M stack) | 1,436.94 → 1,409.38 ($23.7M) | **4/6** | T+A+L+R | FOMC gate |
| 4 | **SOL SHORT** | sweep INTO nPOC 61.68 → rejection 61.2–61.9 (or 60.75 wall reject) | 58.90 → 58.43 → 58.38 | 3.5/6 | T+A+L | watch-grade |
| 5 | **NVDA SHORT** | rejection 133.54–134.87 (PD5-VAH + PD5-HIGH + wall $4.6M) | 132.32 → 131.42 → 129.97 (today POC) | **4.5/6** | T+A+L+R | **10-Q today** + Huang Thu — post-release only |
| 6 | **TSLA SHORT** | rally-rejection 366.0–369.35 (today POC→VAH) | 358.14 → 354.37 | **4.5/6** | T+A+L+F | macro gate |
| 7 | **XAG LONG** | pullback-reclaim 45.44–45.76 (PD-LOW defense + long-wall race 71%) | 46.39 (wall $6.7M) → 46.84 → 46.83 | **4.5/6** | T+A+L+R | post-FOMC (dovish = tailwind; hawkish = veto) |
| 8 | **EURUSD SHORT** | rejection 1.0858–1.0871 (PD-POC ×21 + PD-VAH/HIGH + wall) | 1.0816 → 1.0782 (weekly POC) | **4/6** | T+A+L+F | FOMC — hawkish = tailwind; dovish = veto |
| 9 | **CL SHORT** | rejection 82.38–82.74 (walls + old PD-LOW shelf) | 80.75 → 80.23 | 4/6 | T+A+L | EIA inventories Wed 15:30 UTC |
| 10 | **AVAX SHORT** | rejection 5.79–5.89 (walls + PD-VAH caps) | 5.70 → 5.55 | 3.5/6 | T+A+L | watch-grade |

**WAIT / NO-TRADE:** XRP (battleground at PD-POC, EMA1h MIXED — armed 0.8031–0.8075 → 0.7801/0.7718 only on rejection), DOGE/LINK/ADA/BNB (dense multi-level battlegrounds without trend agreement), USDJPY (**STAND-DOWN — intervention zone 162–163, Hurst 0.429**), XAU (post-FOMC only: hawkish + rejection 3,804–3,838 → 3,733; dovish = no chase above 3,846).

**ENTER NOW: 0 · HIGH-CONFLUENCE ARMED: 6 (BTC-A, BTC-B, ETH, NVDA, TSLA, XAG) · WATCH-GRADE ARMED: 4 · STAND-DOWN: 1 (USDJPY)**. No pre-positioning into FOMC (19:00 UTC today, 25bp hike ~95% priced; dot plot = trigger) or the NVDA 10-Q — armed triggers execute on rejection/sweep-failure evidence, post-gate. Counter-trend longs (e.g., BTC 46,937–46,239 sweep-reclaim) remain prohibited unless the 1h/30d stack flips UP; BTC GEX flip 52,861 is the regime line — reclaiming it would flip dealers long-gamma and void all short formulations.

*Scanner v2 continuity unchanged (112-asset sweep + 5-min heartbeats). Every number above from verified-fresh :3057 pulls (cut 09:45–09:47 UTC); GEX/DOM beyond BTC and FX 1h trend layers labeled UNAVAILABLE (bridge warming / stale source), never assumed.*
