# CG Order-Flow Terminal

> **Single source of truth (2026-11-22):** this repository —
> `github.com/karan1399/Trading-Strategies`, branch `main` — is the
> ONLY canonical copy of the terminal and both engines. All agents, daemons and
> operators push here; `origin` must point at it and no mirror remote exists. The terminal lives at
> the repository root (the earlier `CG-Terminal/` nesting is gone);
> `HFT/` and `Delta-Fibonacci-Institutional-Business/` are siblings. Local
> clones: `git pull --rebase origin main` before any edit. The desk daemon
> (`scripts/desk_daemon.mjs`) auto-syncs `desk/` state through this branch.

An institution-style, **100% live-API** order-flow terminal for the curated
**231-asset universe** (canonical list in `src/lib/universe/curated.ts`; the live
screener reports 231 warm instruments at any moment — always read the count from
the screener, never from prose) with a local continuity engine, live notification feed, and a
bundled **MCP server that plugs straight into Antigravity** for automated
signal analysis and trade formulation.

No API keys required — the terminal speaks the Coinglass web API directly
(same endpoints the coinglass.com website uses in your browser), plus a
**real-time Binance futures WebSocket layer** for the numbers that must
never lag: prices are the exchange tape itself (sub-100 ms, last trade +
best bid/ask), the footprint forming bar accumulates trade-by-trade, and
the order book heatmap carries a live Binance depth column — all merged
on top of the multi-venue Coinglass aggregates without double counting.
Every price badge names its active tier (`real-time` WS · `0.25s` REST ·
`3s` Coinglass), and a shared circuit breaker keeps Binance weight limits
respected under all conditions.

---

## 0. Repository layout (2026-11-22 restructure)

```
.
├── src/                        # `:3000` Coinglass Order-Flow Terminal (Next.js App Router)
│   ├── app/                    #   pages + /api/cg/* routes (all upstream calls)
│   ├── components/cg/          #   tools: Overview · Footprint · Large Orders ·
│   │                           #   Liq Levels · Book Walls · CVD · Binance tier
│   ├── lib/cg/                 #   Coinglass client, signal engine, asset registry
│   ├── lib/live/               #   WS/REST real-time lanes + shared breaker
│   ├── lib/binance/            #   top-200 universe + SIGNED testnet client
│   └── lib/universe/curated.ts #   canonical 231-asset registry
├── liquidation_terminal/       # `:3057` In-House Liq + Legend Pro UI (React 19 + Python P3 engine)
├── quant360/                   # Quant-360° 40-asset Spot/Perp CVD autobot + Cycle 27 walk-forward audit
├── engine/                     # Sovereign / Holy Grail multi-sleeve execution engines & configs
├── research/                   # Standalone MT5 / multi-strategy quantitative research scripts & results
├── mcp/server.mjs              # MCP server: terminal data → Antigravity
├── desk/                       # trade desk: canonical spec, wake inbox, state
├── scripts/                    # operational + research tooling
│   ├── m15_bos_executor.py     #   Level-sweep + M15 closed-candle BOS confirmation auto-executor
│   ├── trading/                #   key_level_auction_tracker.py (5m entries),
│   │                           #   MT5 executor chain, punch engine
│   ├── desk/ (rounds/ audit/)  #   round drivers, evidence builders, audits
│   ├── scanner/ analysis/      #   universe scanners, one-shot analyses
│   ├── research/               #   Coinglass reverse-engineering probes + notes
│   ├── data-pipeline/ ops/     #   backfills, maintenance
│   └── archive/legacy-scripts/ #   historical one-offs (kept for provenance)
├── tests/                      # Root verification suite (`m15_bos_executor`, `cg_sl_tp`, telemetry parity)
├── docs/
│   ├── guides/                 #   install, local, antigravity, protocol guides
│   ├── reports/ research/      #   audit + session reports, business research
├── HFT/  Delta-Fibonacci-Institutional-Business/   # sibling engines
└── scripts/MANIFEST.md         # old→new path map for every moved script
```

Live entry points (invoked by path from package.json / mcp / desk / src)
stay at `scripts/` top level; everything historical moved into the taxonomy
above with every reference rewritten repo-wide.

## 0b. Zone-strike entries (the footprint edge)

The Footprint tab renders proper Coinglass candles: per-asset **row size**
(BTC 5 · ETH 0.5 · BNB 0.3 · XAU 0.3…), zero rows across the full high→low
ladder (the finished-auction anatomy), per-bar POC ring, and the **key
liquidation zones** overlaid as dashed S/L lines.

**The setup**: enter when price *strikes* one of the key liq zones from the
Liquidation Levels tab **and** the 5m footprint prints a *finished auction*
against the strike — top rows zero/dominated:

- **SHORT** — rally into a key short zone, top-3 rows show sells ≈ 0 or
  sell ≥ 3× buy → the auction finished, fade it.
- **LONG** — decline into a key long zone, top-3 rows show buy ≥ 3× sell →
  the decline died, buy it.

Same logic in three places: the **Zone-strike entries** panel on the
Footprint tab (click a candidate to jump the chart to the striking bar),
the CLI scanner, and the agent-side MCP tools.

```bash
python3 scripts/trading/key_level_auction_tracker.py --sym BTC --once
python3 scripts/trading/key_level_auction_tracker.py --sym BTC --watch   # JSON lines
python3 scripts/trading/key_level_auction_tracker.py --scan 30           # curated sweep
python3 scripts/trading/key_level_auction_tracker.py --self-test
```

Zone figures are Coinglass estimates; the scanner never fabricates a
signal — no finished auction, no entry.

## 1. What you get

| Tab | Content |
| --- | --- |
| **Overview** | live price, auction **VAL/POC/VAH** (session 8h · UTC day · UTC month), **EMA 13/89/233** + **RSI(14)** on 15m/1H/4H/1D, **day VWAP ±1σ/2σ/3σ** (anchored at the UTC day open — identical for IST or UTC viewers) |
| **Footprint** | Coinglass-exact signal engine on all three bar types (15m time · auto volume · auto range): Absorption, Divergence, Strong Divergence, Trap, Exhaustion — on the **Coinglass aggregated method** (Binance+OKX+Bybit+Hyperliquid perps, Hyperliquid price-shifted onto the Binance lead kline); signal parity vs their own page engine is machine-verified for BTC/ETH (`scripts/parity-vs-coinglass.ts`) |
| **Large Orders** | whale resting orders ("Open orders") across all supported exchanges, perp + spot, All / Perp / Spot / Invert |
| **Liq Levels + Stops** | 3D/7D/30D liquidation clusters, ±4%, per-asset venue set (metals: Binance+OKX+Bybit), plus the liquidation-heatmap stops map (BTC-only, see §8) |
| **Book Walls** | aggregate order-book depth, bid/ask walls, imbalance, wall events — per-asset aggregate venues (BTC/ETH 5-venue, alts Binance+Hyperliquid, metals Binance) |
| **CVD** | perp/spot/total CVD, taker-buy share, divergence list |
| **Alerts** | **live notification feed** (SSE) — every signal, whale wall, cluster approach, VWAP/RSI/auction event from every tab |

Under the hood:

- **Continuity engine** — on every boot it backfills anything missed while
  the PC was off so the data is continuous, then keeps polling live
  (per-asset m15 klines + the full series set for BTC, see §5).
- **Notification scanner** — computes signals + indicator events + whale
  walls + sweep setups + CVD divergences server-side and pushes them to the
  Alerts tab, `GET /api/cg/notifications`, and the SSE stream
  `GET /api/cg/stream`. For a real-time price in any analysis, poll
  `GET /api/cg/ticker?sym=BTC` (1 s-safe, shared upstream cache).
- **MCP server** (`mcp/server.mjs`) — 20 tools incl. `analyze_setup` for
  one-call trade formulation, `trade_narrative` for the deterministic M1/M2
  verdict, and `paper_book` for the live Virtual Book (agent-setup paper
  outcomes: fills, rung ladder, SL/BE, live R, MFE/MAE, per-model expectancy).
- **Binance top-200 tier** (2026-11-11) — every TRADING USDT-M perpetual on
  Binance, ranked by rolling 24h quote volume, top 200 (auto re-ranked every
  4h). The `BINANCE 200` header button opens the live markets grid
  (browser `!miniTicker@arr` WebSocket, 1s push; server REST fallback at 5s);
  clicking an asset opens the Binance-native symbol view: real-time L2 order
  book (`@depth20@100ms`), trade tape (`@trade`), live candles (REST bootstrap
  + tape-derived forming bar), funding rate / next funding / mark basis /
  open interest, and the **testnet demo order ticket** (see §6).
- **Order-flow tabs on EVERY symbol** (2026-11-11) — the Coinglass aggregate
  toolset (Large Orders · Liq Levels + Stops · Book Walls · CVD · Footprint)
  runs on all 287 instruments, Tier-2 included: whale resting orders across
  every exchange that carries the coin (Binance, OKX, Bybit, Coinbase,
  Bitfinex, Kraken, Crypto.com, Upbit, Gate, Bitget — the support endpoint
  names them per symbol), liquidation-level clusters over Binance+OKX+Bybit
  +Bitget(+Hyperliquid), book walls over the liquidity-heatmap aggregate
  stream (per-coin venue discovery — the stream names a venue without a pair,
  discovery drops it and caches the winning set), and CVD over up to 13 perp
  + 9 spot venues. Price precision for non-registry symbols derives from the
  live price (Binance-style tick spread), and every number stays
  exchange/API-sourced — never fabricated.

## 2. Prerequisites

- **Node.js 20+** (LTS 22 recommended) — https://nodejs.org
- ~500 MB free disk (node_modules + local data store)
- Internet access to `capi.coinglass.com` / `fapi.coinglass.com`

Check: `node -v` should print v20 or higher.

## 3. Install (any OS)

```bash
# 1) clone / unzip the package and open a terminal INSIDE the folder
cd cg-terminal

# 2) install dependencies (2-4 min)
npm install

# 3) create your env (defaults are fine)
cp .env.example .env        # Windows: copy .env.example .env

# 4) run it
npm run dev
```

Open **http://localhost:3000** — first boot backfills ~3 days of m15 klines
**for every asset** plus the full continuity set (order-flow, stopmap, book
walls, liq levels, whale orders) **for BTC** (2-5 minutes; watch the engine
chip in the header: `engine live · 26 series · 0 gaps`), then everything
updates live.

For a long-running setup use production mode (faster, quieter):

```bash
npm run build
npm start
```

`npm start` binds **127.0.0.1 (loopback only)** by default — the terminal
serves its routes unauthenticated, so that is the safe default. To expose it
on your LAN deliberately: `HOSTNAME=0.0.0.0 npm start` (know what you are
doing — there is no auth). The build itself is fully offline-capable (fonts
are self-hosted; only `npm install` needs the network).

## 4. Plug it into Antigravity

1. Start the terminal first (`npm run dev` or `npm start`).
2. In Antigravity open **Settings → MCP → Add custom server** and register:

   ```json
   {
     "mcpServers": {
       "cg-terminal": {
         "command": "node",
         "args": ["/ABSOLUTE/PATH/TO/cg-terminal/mcp/server.mjs"],
         "env": { "TERMINAL_URL": "http://localhost:3000" }
       }
     }
   }
   ```

   (On Windows the path looks like `C:\\cg-terminal\\mcp\\server.mjs`.)
3. Copy `AGENTS.md` (already in the project root) into your workspace root if
   your workspace is a different folder — Antigravity reads it automatically.
4. Test it: ask the agent *"check the terminal feed"* — it should call
   `notifications`, report new events, and for anything `[HIGH]` run
   `analyze_setup` and return a trade card.

### Auto-wake

The agent acts whenever you open Antigravity / start a task — the wake-up
protocol lives in `AGENTS.md` (poll cursor → analyze HIGH events → formulate).
To make it fully hands-off, add an Antigravity **scheduled agent task**
(Agent Manager → schedule / cron) such as:

> "Every 15 minutes: run the CG wake-up protocol from AGENTS.md."

The MCP `notifications` tool keeps its own cursor (`data/mcp-cursor.json`), so
each run only sees genuinely new events.

## 5. Data continuity — how boot resume works

```
data/cg-series/                        ← append-only JSONL stores (keep this folder!)
  kline_Binance_BTCUSDT_m15.jsonl      m15 candles — ONE FILE PER ASSET (12 files)
  bs_usd_<venue>_m15.jsonl             per-venue taker flows (CVD, BTC venues)
  stopmap.jsonl                        liquidation-heatmap windows (BTC)
  bookwalls.jsonl                      depth snapshots (BTC aggregate)
  lto_open.jsonl                       whale open orders (BTC, point-in-time)
  liqlevels_3d.jsonl                   liquidation-level models (BTC venues)
  notifications.jsonl                  the event feed (all assets)
```

Series scope, honestly: **per-asset** history = m15 klines (all 12 assets,
backfilled on boot). The deeper series (taker flows, stopmap, book walls,
whale orders, liq levels) are persisted **for BTC** — the lead asset the
engine archives continuously. The live API serves every asset on every tab
regardless; only the boot-resume archive is BTC-scoped beyond klines.

- **Shutdown → boot**: every series resumes from its last stored timestamp;
  the engine pages upstream history (`endTime` pagination) to close the gap.
  After a weekend off you boot into a fully continuous dataset.
- Point-in-time series (whale open orders) have no upstream history — gaps
  during downtime are marked, not fabricated.
- `notifications.jsonl` grows unbounded by design (the in-memory feed caps at
  the last 2000 events) — it reaches a few tens of MB per year; archive or
  delete it freely, boot re-seeds from the newest rows.
- Increase kline history depth with `CG_ENGINE_BACKFILL_DAYS=30` in `.env`.
- Back up / migrate your PC? Just copy the `data/` folder.
- Every continuity file is capped per-series (`CG_STORE_MAX_ROWS`, default
  60 000 rows) and compacts atomically (temp file + rename) — a crash can
  never corrupt stored history.

## 6. Architecture (everything is pluggable)

```
Coinglass web API (capi/fapi, encrypted handshake — no keys)
        │
src/lib/cg/client.ts + crypto.ts        one shared cached client
        │
 ┌──────┴─────────────────────────────────────────────┐
 │ engine.ts        boot backfill + pollers           │
 │ scan.ts          signal/indicator/whale/liq/cvd    │
 │                 scanner → notify.ts (SSE + JSONL)  │
 │ fp-load.ts       footprint bars (exact page port)  │
 │ market.ts        auction/EMA/RSI/VWAP snapshots    │
 │ cg-signals.ts    Coinglass signal engine (1:1 port)│
 │ assets.ts        the single asset/venue registry   │
 └──────┬─────────────────────────────────────────────┘
        │
src/app/api/cg/*      REST: ticker (1s price), market, signals,
                      notifications, stream, fp, lto, largeorder,
                      liqlevels, stopmap, bookwalls, cvd, kline,
                      orderflow, engine, assets
        │                          │
  UI (localhost:3000)      mcp/server.mjs (Antigravity)
```

Adding an asset = one line in `src/lib/cg/assets.ts` — the tab bar, every
tool, the route venue sets and the per-asset thresholds all derive from that
single registry. Adding a feed = one poller in `engine.ts` + one scanner in
`scan.ts`.

### Binance top-200 tier (Tier-2) + demo trading

```
Binance USDT-M futures public market data (no API key)
        │
src/lib/binance/universe.ts     top-200 by 24h quote volume
                                (exchangeInfo + ticker/24hr, 4h refresh,
                                stale-serve + 30s error backoff)
src/lib/binance/signed.ts       TESTNET-gated signed client
src/app/api/binance/*           universe · quotes · klines · market ·
                                account · order
        │
 ┌──────┴──────────────────────────────────────────────┐
 │ mini-feed.ts    browser !miniTicker@arr → 200-grid   │
 │ sym-feed.ts     browser @depth20@100ms / @kline /    │
 │                 @forceOrder for the active symbol    │
 │ direct.ts       browser-direct fapi fallbacks        │
 │                 (CORS is open) when the host IP is   │
 │                 fapi-banned                          │
 └──────┬──────────────────────────────────────────────┘
        │
 BinanceMarkets (grid) · BinanceView (book/tape/candles/
 funding/OI) · DemoAccountPanel (testnet order ticket)
```

**Demo trading safety gate**: order placement is refused server-side unless
`BINANCE_MODE=testnet` — a mainnet key can be *read* via
`/api/binance/account` but can never trade through this terminal. Credentials
live only in `.env` (gitignored): `BINANCE_API_KEY` / `BINANCE_API_SECRET` /
`BINANCE_MODE` (futures testnet keys: https://testnet.binancefuture.com).
Quantities/prices are rounded to the exchange's own tick/step precision from
the live exchangeInfo registry before submission.

## 7. Security & troubleshooting

Local trust model, layered:

- `npm start` binds **127.0.0.1** by default (`HOSTNAME` to override).
- A Next.js middleware rejects **cross-site/cross-origin calls** to mutating
  API routes, so a random web page cannot fire `POST /api/cg/engine/backfill`
  from your browser (that route also has a 30 s cooldown + single-flight).
- All API params are validated (asset allowlist / shape checks / clamped
  ranges) and every module-level cache is size-bounded.
- The optional `Caddyfile` reverse proxy (`localhost:81`) is another layer,
  not a substitute — see the comments inside it.

| Symptom | Fix |
| --- | --- |
| `EADDRINUSE :3000` | another app holds the port: `npm run dev -- -p 3100` and set `TERMINAL_URL=http://localhost:3100` for MCP |
| market/footprint tab empty for >2 min | Coinglass rate-limits anonymous bursts — reload; the engine retries automatically (429s back off via Retry-After) |
| stopmap error `code 40000` | that heatmap window needs a Coinglass login upstream (anonymous = 24h view). XAU/XAG stopmap is login-only |
| Binance stats show `browser-direct (host fapi-banned)` | the terminal host's egress IP carries a transient Binance weight ban (429/418) — data still flows browser-direct; the shared breaker re-probes every 60s and recovers automatically |
| `node: command not found` | install Node 20+ and reopen the terminal |
| MCP tool says `fetch failed` | the terminal isn't running — start it first (`npm run dev`) |
| Windows PowerShell `cp` error | use `copy .env.example .env` |
| want LAN access | `HOSTNAME=0.0.0.0 npm start` — unauthenticated, LAN-only, know your network |

## 8. Honest data notes

- Every displayed number comes from the Coinglass API or is computed from it
  (EMA/RSI/VWAP/auction from live klines; signals from live order-flow).
- Liquidation levels, whale orders and the stops map are Coinglass **model
  estimates** (they reconstruct positions from public data) — treat them as
  high-quality estimates, not exchange ground truth.
- XAU/XAG trade as USDT-margined perps on Binance/OKX/Bybit; no Hyperliquid
  venue, no anonymous stops map for metals.
- **This is an unofficial, personal-use client.** It replicates the
  logged-out browser handshake against Coinglass's web API: no SLA, no
  guaranteed rate budget, and the scheme can change on their side at any
  time (the terminal degrades gracefully to stale/cached data). Treat it as
  a local analytics tool, not a redistributable data feed, and respect
  Coinglass's terms of service for anything beyond personal use.
- Nothing here is investment advice.
