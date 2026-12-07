# Entry Signal Scan — 2026-12-07 17:00 UTC (Phase-1 $200 Sprint)

**Method:** 151-symbol MT5 1H parquet → D1 EMA20/50 trend gate → H1 trend-aligned pullback
limit-entry backtest (orderflow filter: volume ≥1.1× avg, 3-bar aggression CLV sign, RSI 45–55),
entry = 0.5 ATR from signal close, stop = 1.2 ATR, TP1 = 1R, 40-bar fill window, conservative
same-bar both-hit = loss. Two passes: 2R-target market scan (151 syms) and 1R-target **limit**
scan (45 liquid syms) which measures **P(fill), P(TP|fill), P(fill ∧ TP)** separately.
Live prices anchored from the terminal bridge (BTC 47,927 / ETH 1,473 / XAU 3,759) and web.
**Parquet ends 11-20/11-22 (16–17 days stale) — all structural; verify live levels in terminal.**

## Market Sentiment (web, 2026-12-07)

- **Crypto:** Extreme Fear (F&G 2–8, all-time low 2). Relief bounce after quantum-FUD crash —
  BTC 40,832 → reclaimed 48k (+7–9%), ETH ~1,475, but **still below ALL daily EMAs**
  (50d 65,039 / 200d 72,832); ETF outflows $535M (Dec 4); analysts warn dead-cat bounce.
- **FX/宏观:** DXY ~104.9 (21-mo high area); Nov NFP **−6k** vs +90k expected; **FOMC Wed Dec 9
  ~91.5% priced +25bp**; CPI Thu. EURUSD 1.0825, GBPUSD 1.2986, USDJPY 160.80.
- **Equities:** SPX 7,297 (−1.5% Fri), NDX −2.6% (OpenAI revenue miss) — defensive week.
- **Metals:** Gold 3,755–3,811 range, H1 higher-low structure (bullish) vs D1 still down —
  conflict; weak payrolls support gold. Silver net-short (squeeze fuel), ~$46–47.

## Universe HTF (D1 EMA20/50, parquet)

151 symbols: **117 DOWN · 19 UP · 15 RANGE.** Terminal 21-universe: all DOWN except XMR (RANGE).
Today every crypto/metals asset is bouncing +5–9% → D1-aligned play = **sell the bounce**.

## Tier A — Core Candidates (session-open now, WR ≥71%, fill ≥88%)

| # | Signal | Side | WR (TP1) | P(fill) | **P(fill∧TP)** | D1 | Entry (sell/buy limit) | SL | TP1 / TP2 | Risk |
|---|--------|------|----------|---------|----------------|----|------------------------|----|-----------|------|
| 1 | **BTCUSD.pi** | SHORT | **71.9%** | 88.5% | **23.2% (#1)** | DOWN ↓ | **48,050–48,250** (fade bounce into 48k supply; live 47,927) | **48,950** (1.6% ≥ PIT-22 1.5%) | 47,350 / 46,550 | $6 stressed → **0.006 BTC** |
| 2 | **GBPUSD.pi** | SHORT | **71.4%** | 89.3% | 18.8% | DOWN ↓ | **1.3000–1.3010** (0.5 ATR bounce; live 1.2986) | 1.3017 (16p) — widen to 1.3040 if liq shelf nearby | 1.2984 / 1.2968 | $6 → **~0.031 lots** (0.01 lot = safe $3.50) |
| 3 | **EURAUD.pi** | LONG | **71.3%** | 89.6% | 15.0% | **UP ↑** (20d-high breakout 1.6590) | **1.6530–1.6545** pullback (0.5 ATR; parquet close 1.6562 — verify live) | 1.6498 (37p) | 1.6572 / 1.6610 | $6 → **~0.013 lots** |
| 4 | **NZDUSD.pi** | SHORT | **71.9%** | 91.6% (highest) | 18.0% | DOWN ↓ | **0.5475–0.5485** (H1 EMA20; live ~0.545 — verify) | 0.5496 (11p) | 0.5464 / 0.5453 | $6 → **~0.047 lots** |

**Confluence per pick**
1. **BTC S:** D1 down below all EMAs + extreme-fear bounce + ETF outflows + P(fill∧TP) best in
   universe + risk-off. *If prior book BTCUSD S #214745905 still open (currently in profit,
   BE 48,380): treat as ADD-ON, combined BTC heat ≤ $12 — or skip (already covered).*
2. **GBPUSD S:** D1 deep below EMA20 (1.0825-style USD strength, DXY 104.9), risk-off bid for
   USD, FOMC-hike support, clean spread (PIT-18 ≈0.06). *Not EURUSD (66.9%) — EUR conflict
   with pick 3.*
3. **EURAUD L:** only liquid D1-UP major; risk-off = AUD weakest leg (EURAUD rises); at 20d
   high (breakout posture); low correlation vs prior book (+0.11 avg). Was also an EV-pass
   bilateral candidate (+0.27R) — passes both WR and EV screens.
4. **NZDUSD S:** highest fill rate of all majors; commodity-currency weakness in risk-off;
   D1 clean down. *Overlap: picks 3+4 both express antipodean weakness (~0.5 corr) — optional
   4th, add only if you want more shots; core heat = picks 1–3 = **$18 stressed**.*

**Heat check:** core 3 × $6 = $18 stressed ≤ $80 halt ✓ (worst realistic day −$18 ≈ −0.7%).

## Tier B — Conditional (second wave / verify live first)

| Signal | Side | WR | P(fill∧TP) | Condition |
|--------|------|----|------------|-----------|
| GBPJPY.pi | SHORT | **77.9% (best FX)** | 16.2% | Only if prior CHFJPY S closed (corr +0.76 JPY-stack). D1 ↓, risk-off → JPY bid. Entry ~208.10–208.40, SL 208.90, TP 207.40/206.70 |
| XPTUSD.pi | SHORT | **78.2%** | 17.2% | Thin/stale (16d). Half-size only. D1 ↓ (parquet 1,295) |
| US2000.p | SHORT | 60.8% | 20.9% | US session ✓, Fri risk-off, **but indices parquet stale (SPX live 5% ABOVE parquet close) — verify D1 live first**. Entry/SL from live chart, not parquet |
| USWTI.p | SHORT | 60.0% | 15.2% | D1 ↓ strongly (84.8 vs EMA20 89.8) but 16d stale — verify live. Session ✓ |
| XAUUSD.pi | SHORT | 66.2% | 13.9% | **Only into 3,800–3,811 resistance** (web). H1 structure bullish → conflict; FOMC Wed risk. SL >3,823 weekend high, TP 3,755/3,715 |
| STOXX50 / SWISS20 / FR40 / GER40 | SHORT | 75–78% | 16–19% | **Europe CLOSED — execute tomorrow ≥07:00 UTC if D1 still ↓** |

## Tier C — Rejected (with reason)

- **EURMXN L** (72.7% WR): spread 105p vs stop 79p → **PIT-18 FAIL** (1.33 > 0.20).
- **FIL / GRT / ZEC / micro-alts** (67–73% WR): **PIT-22** micro-alt spread expulsion on CFD.
- **JP225 / HK50**: Asia CLOSED (reopen 00:00 / 01:30 UTC).
- **SP500 (54.1%) / NAS100 (51.0%) / USDJPY (53.6%) / DJ30 (57.7%)**: below WR floor.
- **ETH/SOL/XRP/LTC/BNB shorts**: real WR 63–69% but correlated with pick 1 (BTC) — one crypto
  short per book (PIT-19).
- **AUDJPY / CHFJPY / EURJPY shorts**: JPY-stack vs prior book CHFJPY S — pick one JPY vehicle.

## Prior-book overlay (13:14 snapshot — still valid)

- CLOSE: EURUSD S #214731558 (E[d$] −5.99, Pw 0%), EURCAD S #214805407 (21d CI fail).
- HOLD: SPX500 S (BE 7301), BTCUSD S (BE 48,380 — **now in profit at 47,927**), ETHUSD S,
  XRPUSD S (⚠ widen SL 0.8062 → >0.8076 GEX flip), CHFJPY S, GBPSGD S, ADS L.
- Pending giants AUDCAD $28.56 / EURJPY $33.97 / CADCHF $38.14 → CANCEL/REPLACE (cap breach).
- USDMXN re-anchor (+1.22 sH1 away); HK50 keep (Asia closed, rests).

## $200 Phase-1 Math (honest)

- Account: **Blueberry Funded $2,500 → Phase 1 target equity $2,700 (=+$200)**.
  Max **$6 stressed risk/trade**; daily halt $80 loss; total floor $2,250.
- Per **filled** trade EV ≈ 0.71×$6 − 0.29×$6 ≈ **+$2.50** (at TP1=1R; PIT-09 auto-BE at +1R
  protects). Per **placed** order EV ≈ +$0.70 (73% expire unfilled = free option).
- Realistic throughput: 3–4 resting orders re-armed across the session → ~6–10 fills/day →
  **EV ≈ +$15–25/day** at maximum compliance.
- **Crossing +$200 in ONE day from flat is not reachable at $6/trade with a selective high-WR
  style** — it needs ~40–80 net fills. Run the gap: `gap = 2700 − equity` (run
  `python scripts/mt5_cg_trader.py --status` on Windows).
  - gap ≤ ~$25 → today's Tier A can close it statistically.
  - gap larger → this set starts a **multi-day climb** (spec allows 14-day cycle, min 3 days;
    ALPHA EAs co-trading on the same account may already contribute — read-only per PIT-05).
- Do NOT raise risk above $6 to compress time — that is the one rule that protects the
  $100 daily halt and the $250 total floor.

## Execution Checklist (per desk spec)

1. `--calc-risk <SYM> <ENTRY> <SL> --max-risk 6.00` → round lots DOWN (advisory, Windows).
2. Passive limit only; `comment=cg_terminal`, `magic=42001`.
3. Auto-breakeven at +1R (PIT-09). Cancel if unfilled and price >1.5% away >8 bars (PIT-06).
4. Verify SL in cold zone via terminal liquidation/GEX panels (PIT-16/21); widen → re-size.
5. PIT-18 spread/stop ≤0.20 at dispatch (all Tier A pass on parquet spreads).
6. ±2 min news freeze around red folders — **none rest of Monday; FOMC Wed is the wall.**
7. Halt at −$80 intraday. Stop for the day at +$200 (target hit) — do not give it back.
8. Every Alpha_* ticket: hands off (PIT-05).
