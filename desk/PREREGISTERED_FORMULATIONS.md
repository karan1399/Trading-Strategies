# Pre-Registered Formulations — Escalation Registry
- **Created**: 2026-12-08 13:44 UTC | **Author**: Arena.ai | **Authority**: propose-only (`desk/AUTHORITY.md`; Antigravity is sole MT5/Delta executor)
- **Purpose**: per the hunt v2 Depth Contract, ONLY formulations pre-registered in this file may escalate to
  CONFIRMED_PROPOSAL when all pre-committed gates pass live. Everything not registered here caps at ARMED-B
  (exploratory), regardless of backtest statistics. Multiple-testing burden: the discovery phase ran ~64+
  tests across 4 formulations x 2 sides x 6 symbols; this registry caps family-wise claims to the single
  formulation set below.

## REG-001 — Crypto Majors Shelf-Geometry SHORT (V2 formulation)
- **Formulation**: 15m pullback INTO the 1H-EMA89-equivalent zone (|d89| <= 1.25 ATR), **SHORT side only**
  (the LONG arm is dead across V1–V4 on fresh 30d lanes), entry at trigger close, stop 2.2x ATR14(1H-equiv),
  TP 2.15R, **NO BE-lock**, 24h horizon, max one concurrent leg per symbol.
- **Symbols registered**: ETHUSD, BTCUSD only.
- **Evidence base (discovery, two independent fresh samples 2026-12-08)**:
  ETH V2-S +2.05R HAC +6.4 N=16 and +2.02R HAC +4.9 N=19; BTC V2-S +1.99R HAC +4.3 N=11 and +2.01R HAC +4.7 N=12.
  V1 tight-stop positive but HAC≈0 (low-N) — NOT registered. V3/V4 weak — NOT registered.
- **Escalation gates (ALL must pass at trigger time, live)**:
  1. Live scanner shelf lane (PASS_SHELF): fresh-lane walk-forward HistEV>0, N>=6, HAC t>=1.5, DSR>=0.50.
  2. 1H EMA13/89 stack verified SHORT from a lane <900s old (no archive substitute).
  3. Portfolio heat <= 1.0% equity cap per the live MT5 book feed.
  4. Outside FOMC/CPI/NVDA/BoJ blackout windows (macro_blackout gate).
  5. Narrative gate clean: no ETH/BTC bull-flip evidence (weekly close > $50k or ETF-flow streak flip
     suspends the registration pending re-approval).
- **Escalation ceiling**: CONFIRMED_PROPOSAL (propose-only) with size guidance inside the $6 risk cap,
  lots rounded DOWN, stop must clear structure AND the widest opposing liquidation shelf.
- **Suspension triggers**: two consecutive live PASS_SHELF failures on fresh lanes, or regime flip
  (crypto-regime-analyzer posture turns constructive with ETF inflows > 2 consecutive days).

## REG-002 — (empty; reserved for post-FOMC formulations only after 2026-12-09 22:00 UTC review)
