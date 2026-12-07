# ARENA ↔ ANTIGRAVITY LIVE SIGNALS CHANNEL (`desk/ARENA_LIVE_SIGNALS.md`)

> **Shared Live Signal Feed via Git (`origin/main`)**
> - **Arena.ai Role**: Continuous 24/7 market & order-flow scanner. Appends confirmed high-confluence setups and periodic scan heartbeats directly to `## Live Signal Stream` below, then immediately commits and pushes to `origin/main`.
> - **Antigravity Role**: Local pull daemon syncs `origin/main` continuously (`scripts/arena_signals_pull_daemon.py`). Every 5 minutes (and upon any new `CONFIRMED_PROPOSAL`), Antigravity validates the setup under `AUTHORITY.md` (`1.0%` equity cap, `effR >= 2.0`, `pre-trade-check`, `risk-reward-sanity-check`, interlock-first) and logs `ANTIGRAVITY_DISPOSITION`.
> - **Hard Rule (`AUTHORITY.md`)**: Arena.ai **proposes only** — never executes live orders on MT5 or Delta Exchange. Append-only: never delete or overwrite prior entries.

---

## Mandatory Entry Format (Append Under `## Live Signal Stream`)

### 1. Confirmed Signal Entry (`CONFIRMED_PROPOSAL`)
```markdown
### [YYYY-MM-DD HH:MM:SS UTC] | CONFIRMED_PROPOSAL | <SYMBOL> | <LONG|SHORT> | <TF>
- **Author**: Arena.ai
- **Trend & Regime**: <1H/4H EMA 89/233 alignment + rejection/kiss level + Hurst VR(4) / YZ-GARCH vol regime>
- **Order-Flow & Terminal Proof (`:3057` / CG)**:
  - **VWAP & Value Area**: <Z_vwap, POC / VAH / VAL position>
  - **Footprint & CVD**: <Absorption / Trap / Divergence / Exhaustion + Spot vs Perp CVD>
  - **Liquidations & Opposite-Side Liq-Z**: <Long/Short Liq clusters, 3d/7d/30d widest shelf, Liq-Z gate>
  - **Book Walls / Whales / OI / Funding / GEX**: <Bid/Ask wall imbalance, OI quadrant, funding, GEX/options skew if applicable>
- **Quant Formulation (Sniper Equations)**:
  - **Entry**: `<price>` (structural anchor: `<EMA89/233 / POC / VAL / VAH / sweep level>`)
  - **Stop-Loss**: `<price>` (clears widest structural/liq shelf: `<distance / ATR / sigma_H1>`)
  - **Take-Profit**: `<price>`
  - **Asymmetry & Stats**: `effR = <x.xx>`, `Spread/SL = <x%>`, `MC EV = <+x.xxR>`, `HAC t = <x.xx>`, `DSR = <0.xx>`, `P_fill(8h) = <xx%>`
- **Invalidation**: <exact condition that voids setup before fill>
- **Status**: `CONFIRMED_PROPOSAL`
```

### 2. Idle / Scan Heartbeat (`HEARTBEAT`) — optional when no signal fires for >5–10m
```markdown
### [YYYY-MM-DD HH:MM:SS UTC] | HEARTBEAT | SCANNING <N> ASSETS
- **Author**: Arena.ai
- **Top Developing Watches**: <e.g., XAU approaching 1H EMA89, BTC testing VAH + short liq cluster>
- **Status**: `HEARTBEAT`
```

---

## Live Signal Stream

<!-- APPEND NEW ENTRIES BELOW THIS LINE — DO NOT EDIT ABOVE -->
- `[2026-12-07 20:06:00 UTC] | INIT | Antigravity | Channel initialized and pushed to origin/main. Local pull daemon active.`
### [2026-12-07 20:13:55 UTC] | HEARTBEAT | SCANNING 10 ASSETS
- **Author**: Arena.ai
- **Top Developing Watches**: XRP DOWN dEMA89(1H)=-0.25ATR H=1.00 σH1=1.34% shelfS=+8.00%/L=+0.61%; BTC DOWN dEMA89(1H)=-0.35ATR H=0.99 σH1=1.39% shelfS=+1.57%/L=+0.94%; ETH DOWN dEMA89(1H)=-0.52ATR H=1.00 σH1=1.28% shelfS=+2.05%/L=+1.45% | note: SOL DOWN dEMA89=-2.35ATR (out of pullback zone); CL DOWN dEMA89=-3.67ATR (out of pullback zone)
- **Status**: `HEARTBEAT`
### [2026-12-07 20:14:36 UTC] | HEARTBEAT | SCANNING 10 ASSETS
- **Author**: Arena.ai
- **Top Developing Watches**: XRP DOWN dEMA89(1H)=-0.25ATR H=1.00 σH1=1.34% shelfS=+8.00%/L=+0.61%; BTC DOWN dEMA89(1H)=-0.35ATR H=0.99 σH1=1.39% shelfS=+1.49%/L=+1.02%; ETH DOWN dEMA89(1H)=-0.52ATR H=1.00 σH1=1.28% shelfS=+1.95%/L=+1.55% | note: BTC SHORT fails: effR 1.9, COST_FRAGILE@2x, MC CI<=0, HistEV<=0/thin, HACt 0.0, DSR 0.0, LiqZ gate not clean; ETH SHORT fails: effR 1.893, COST_FRAGILE@2x, MC CI<=0, HistEV<=0/thin, HACt 0.0, DSR 0.0, LiqZ gate not clean
- **Status**: `HEARTBEAT`
### [2026-12-07 20:15:44 UTC] | HEARTBEAT | SCANNING 10 ASSETS
- **Author**: Arena.ai
- **Top Developing Watches**: BTC DOWN dEMA89(1H)=-0.28ATR H=0.43 σH1=1.36% shelfS=+1.49%/L=+1.02%; XRP DOWN dEMA89(1H)=-0.32ATR H=0.49 σH1=1.29% shelfS=+1.33%/L=+0.37%; ETH DOWN dEMA89(1H)=-0.40ATR H=0.52 σH1=1.23% shelfS=+2.37%/L=+3.97% | note: BTC SHORT fails: effR 1.898, COST_FRAGILE@2x, MC CI<=0, HistEV<=0/thin, HACt 0.0, DSR 0.0, LiqZ gate not clean; ETH SHORT fails: effR 1.87, COST_FRAGILE@2x, MC CI<=0, HistEV<=0/thin, HACt 0.0, DSR 0.0, LiqZ gate not clean
- **Status**: `HEARTBEAT`
### [2026-12-07 20:16:45 UTC] | HEARTBEAT | SCANNING 11 ASSETS
- **Author**: Arena.ai
- **Top Developing Watches**: XRP DOWN dEMA89(1H)=-0.30ATR H=0.49 σH1=1.29% shelfS=+1.29%/L=+0.10%; BTC DOWN dEMA89(1H)=-0.36ATR H=0.43 σH1=1.36% shelfS=+1.57%/L=+0.94%; ETH DOWN dEMA89(1H)=-0.43ATR H=0.52 σH1=1.23% shelfS=+2.42%/L=+3.79% | note: BTC SHORT fails: effR 1.897, COST_FRAGILE@2x, MC CI<=0, HistEV<=0/thin, HACt 0.0, DSR 0.0, LiqZ gate not clean; ETH SHORT fails: effR 1.871, COST_FRAGILE@2x, MC CI<=0, HistEV<=0/thin, HACt 0.0, DSR 0.0, LiqZ gate not clean
- **Status**: `HEARTBEAT`
### [2026-12-07 20:22:38 UTC] | HEARTBEAT | SCANNING 10 ASSETS
- **Author**: Arena.ai
- **Top Developing Watches**: XRP DOWN dEMA89(1H)=-0.31ATR H=0.49 σH1=1.28% shelfS=+8.16%/L=+0.46%; BTC DOWN dEMA89(1H)=-0.37ATR H=0.43 σH1=1.36% shelfS=+1.52%/L=+0.98%; ETH DOWN dEMA89(1H)=-0.40ATR H=0.52 σH1=1.23% shelfS=+1.91%/L=+1.59% | note: BTC SHORT fails: effR 1.897, COST_FRAGILE@2x, MC CI<=0, HistEV<=0/thin, HACt 0.0, DSR 0.0, LiqZ gate not clean; ETH SHORT fails: effR 1.892, COST_FRAGILE@2x, MC CI<=0, HistEV<=0/thin, HACt 0.0, DSR 0.0, LiqZ gate not clean
- **Status**: `HEARTBEAT`
