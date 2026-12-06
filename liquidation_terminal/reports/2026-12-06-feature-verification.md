# Terminal feature verification — follow-up to the failed chart screenshot

## Latest update — institutional research, 2026-12-06 08:44 UTC

**LIVE ACCEPTANCE REMAINS BLOCKED.** The expanded actual-port-3057 suite
finished with **24 failures / 3 passes** (27 checks). All three new chain
monitors failed with HTTP 502 / upstream TLS EOF, in addition to the 21
previous market-data failures. Passing checks establish disabled execution,
the evidence registry and honest institutional unavailable-state rendering,
**not functioning live market/chain data**. No Cloudflare credential test,
tunnel, network-policy bypass or real trading action was performed.

Installed all **121 requested portable skills** (103 awesome-ai-agent-skills,
18 LLMQuant category packages), pinned and hashed with license copies. Seven
relevant references informed this change; other skills are installed, not
claimed as applied/executed. No LLMQuant Data connection or blanket security
audit is claimed. See `skills/INSTALLED.md` and the complete catalog/manifest.

Added the Institutions dock tab: selected public IBIT, Binance and Bitfinex
BTC addresses with provenance tiers/dates and partial-coverage warnings;
official BUIDL token contract is reference-only. Transfers never imply a
buy/sell. Tesla/SpaceX lack supported exact-address integration, Bitwise's
public list was retired, and Tether attribution conflicts remain unresolved.
See `liquidation_terminal/research/README.md` for sources and limitations.

Latest local checks: build passed; 24 Node tests passed; **221 Python tests
passed**, including skill integrity and chain-parser/cache/HTTP regressions.
Full fixture browser run: **16 passed / 1 timeout** in the existing footprint
controls workflow (60-second bound), while both new institutional scenarios
passed. Targeted rerun of that footprint workflow and both institutional workflows:
**3 passed (54.0s)**, with the same assertions and 60-second bound. This does
not erase the full-run timeout. No fixture outcome substitutes for actual live success.

The upstream `version-control/SKILL.md` includes literal conflict markers in
a fenced teaching example (lines 66–70). The file matches its pinned hash;
`git diff --check` flags that example, not an unresolved repository merge.
No upstream skill content was altered to hide it.

The user requested merging this work into main for local testing. This is a
**source-code handoff for local verification**, not a live-ready release.

## Prior status — actual port 3057 gate, 2026-12-06 08:24 UTC

**DELIVERY BLOCKED.** After further fixes and restarting the real read-only
server, the new non-fixture acceptance command `npm run terminal:test:live`
failed **21 of 22 checks**. Only the disabled-execution check passed. The
historical chart still returns HTTP 502 with upstream TLS EOF. All seven
chart timeframe gates and the required feed/analytics gates failed. These
failures have not been skipped, marked expected, or replaced with test data.

The required Gravitas live validator failed with event
`0017b83672f18d812dc3a93087f0440444e97f43520bcd01def25942d757d530`.
Fixture success cannot satisfy this separate acceptance criterion.

Additional fixes made in this round:

- Propagate upstream coverage for crypto/FX venue feeds, liquidation tape,
  iceberg/DOM/deep-trade outputs, wallet snapshots and BOS/sweep radars. A valid
  empty event list differs from unavailable upstreams. Partial coverage stays
  degraded; all-source failures become HTTP 502, including their diagnostics.
- Require a usable matched venue for trade/book detection; reject crossed,
  missing-sided and non-finite books rather than merging corrupt inputs.
- Stop silently serving expired HTTP data as fresh during exchange cooldowns.
  Unavailable source results cannot replace the last successful cache entry.
- Do not cache a wallet snapshot if orders or account-state retrieval failed.
- Show feed-local warnings and retained-data caveats in the order-flow panel;
  an empty footprint ladder no longer claims to be a live bar.
- Fix the local risk calculator's wrong-side stop/target acceptance, invalid
  inputs and editable >1% ceiling. Add manual long/short selection, label its
  account as hypothetical and its result as a local check, not live approval.
- Exercise positive production quant equations with unknown equity (zero
  recommended risk), manual sizing/persistence, source failure/recovery,
  wall filtering/sorting/CSV/pins and confluence/tier highlighting. Tier
  highlighting is now a keyboard-accessible toggle with pressed state.

Latest code regression results: production build PASS, **24 Node tests PASS**,
**184 Python tests PASS**, and **15 fixture-backed browser workflows PASS**
(final full-suite validator 314880 ms; event
`7673cd3413bfb59326ffe4b7952f861390da117a6146680562f266aae24a14d2`).
Initial new wall-test assumptions about first-click sort direction and tier
controls were corrected to the actual descending-first and level-highlighting
behavior; no live-data assertion was weakened to make the real gate green.

This sandbox's permitted outbound hosts do not include the exchange APIs.
Making the actual terminal function requires an exchange-connected runtime;
application changes cannot authorize network access. No alternate production
fixtures, external relay, credentials or trading action was used to evade
that restriction. Even with connectivity restored, remaining live
reconciliation, full source audit, alerts and operator-host MT5 acceptance
are still mandatory. The PR remains a draft, not a delivery.

The sections below preserve the earlier verification history and its bounds;
the test totals and completed local risk/quant/table checks above supersede
those earlier local results.

**Overall acceptance: INCOMPLETE. Do not treat this as a live-trading delivery.**

The earlier browser smoke checked mounted canvases, not a functioning data
workflow. That was insufficient. This follow-up adds repeatable browser
integration tests and separates their evidence from unavailable live services.

## Screenshot failure and actual observations

- The screenshot shows HTML being parsed as chart JSON (`Unexpected token '<'`).
- A direct request to the isolated UI-only backend returned JSON HTTP 502 with
  an upstream TLS/SSL EOF error. The screenshot's HTML response is different
  from the directly observed backend body; the exact proxy transformation has
  **not** been proven.
- The browser's price WebSocket is independent of the Python backend's market
  API connections. A green WS status does not establish historical candle,
  footprint, options, tape or analytics availability.
- The sandbox restricts outbound hosts; exchange endpoints are not permitted.
  A fixture-backed chart cannot remove that deployment restriction.

## Concrete fixes

1. Non-JSON responses now produce an actionable API/server/proxy diagnostic,
   including HTTP status, rather than an exposed JSON parser exception.
2. A data-API health banner distinguishes failing/cached APIs from price-WS
   health, retains endpoint diagnostics, and offers retry. Intentional caller
   cancellation is not reported as an outage. This is route-level health,
   **not** per-venue/per-symbol completeness certification.
3. Quant failures no longer leave the drawer claiming it is perpetually
   computing after the loader has finished.
4. The daily chart had a real calculation failure: a 45-bar rolling window
   requested 50 minimum observations. The minimum is now bounded by the
   window; regressions cover every offered chart timeframe.
5. Timeframe switches could update the previous rendered series with an older
   forming candle, producing repeated `Cannot update oldest data` exceptions.
   Chart updates now require matching market/timeframe and monotonic rendered
   timestamps.
6. Quote/DOM HTTP routes now reject missing, zero, negative or non-finite
   prices instead of presenting them as healthy empty market data.
7. Quant sizing previously supplied a positive minimum risk even with zero
   account equity. Unknown/invalid equity now gives zero risk; the preferred
   sleeve floor cannot override the 1% equity ceiling or book cap. Quant cache
   identity includes equity. These are analytics safeguards, not a complete
   strategy/order-risk audit.

## Automated evidence

- Production terminal build: passed locally.
- Frontend detector/transport tests: **19 passed** locally.
- Python terminal tests: **152 passed** locally.
- Browser integration suite: **11 scenarios passed** in the final local run
  (246 seconds). One intervening run exceeded Gravitas's default 300-second
  wall-clock budget while a separate screenshot browser was running. That
  timeout remains in the evidence log; the final isolated rerun used an
  explicit 720-second bound, made no source changes and passed. CI reruns the
  complete suite for the final patch; inspect its current result separately.
- Restarted the actual non-fixture preview with current code and inspected
  desktop/mobile screenshots. It shows the chart-unavailable state and API
  degradation warning; the execution switch is disabled. The footer remains
  below the chart, mobile has no horizontal overflow, and this observation
  produced no browser page errors. This is failure-state verification, not a
  restored live chart.
- Gravitas explicitly executed declared build, Node, Python and browser
  validators with hash-linked evidence. No native Arena hook integration was
  installed, and no tool-generated receipt is a live-trading certification.

### What the browser scenarios actually cover

The browser launches a separate test-only HTTP process. It uses the production
handlers, chart/footprint/signal calculations and bundled frontend, with
explicit deterministic market/ledger inputs. It never constructs a trading
worker. External browser requests are blocked and server urllib requests fail
closed. Those fixtures are confined to `tests/browser/fixture_server.py` and
are **never** loaded by the production launcher or preview.

| Feature | Fixture-backed checks | Live acceptance |
| --- | --- | --- |
| Candlestick chart, heatmap/wall payload | Nonempty candles, heat cells and walls; raster output is painted, not merely mounted; metrics and ladder render | BLOCKED: historical candle API TLS/network failure |
| All 7 timeframe buttons | Selected timeframe reaches HTTP and returns the series; no browser page errors, including 1D | BLOCKED on exchange-connected host |
| Model 1/2/3, coin/pair, history ranges | HTTP query and payload identity; quick ranges | BLOCKED on exchange-connected host |
| Market search | ETH selection changes request, chart readout and price | BLOCKED for actual exchange data |
| Footprint and FP+Liq | Mode controls, cluster styles, tick request and covered rows | Live trade/footprint reconciliation UNVERIFIED |
| Display settings | Overlay toggles, palettes/sensitivity/lens, save and reload | Visual/numeric equivalence across every configuration NOT certified |
| Replay and focus | Enter, step, play, pause, exit; focus exit | Full point-in-time replay semantics/backtesting NOT certified |
| Tape | Seeded record renders; venue and notional filtering | Live ingestion and venue completeness UNVERIFIED |
| Iceberg, DOM, Deep Trades, whales | Seeded records render; pin and clear levels | Real venue detection, wallets and upstream reconnect behavior UNVERIFIED |
| Signal monitor | Opens, rules summary and sound-toggle state interact | Audible output and real alert-to-market reconciliation UNVERIFIED |
| Sweep and Risk side panels | Navigation/rendering exercised | Sweep forecasts and manual risk calculator NOT fully accepted |
| All 6 analytics drawers | Open/close; quant unavailable/retry state | Options/GEX and live quant inputs UNVERIFIED |
| Read-only control | Disabled browser switch; HTTP toggle rejected | No live order-placement test performed or authorized |
| Failure/recovery and mobile | Inject exact HTML 502; meaningful error; retry returns to populated chart; mobile settings/flow and no horizontal overflow | Original external preview proxy transformation UNVERIFIED |

## Direct live-API probe of the isolated sandbox preview

A read-only probe of the real, non-fixture preview observed:

- Health, engine status and universe endpoints respond; execution controls are
  disabled.
- Chart, footprint, signals, confluence, sweep timing and quant returned JSON
  502 with upstream TLS EOF failures.
- Live stats returned a null price; DOM returned zero mid and empty sides.
  The new HTTP boundary treats these as unavailable instead of healthy zeros.
- Tape, icebergs and deep trades returned empty event lists. Whales returned
  no orders; GEX reported unavailable. **Empty responses are not proof of zero
  market activity or healthy exchange coverage.** The multi-venue upstream
  functions still swallow some failures; comprehensive source-health
  propagation remains unfinished.

The probe used only GETs. No production ledger, venue order or execution-enable
operation was used. Raw local probe and REA evidence live under ignored
`.cache/terminal-review/`.

## Remaining acceptance work — mandatory before claiming end-to-end delivery

1. On the authorized operator's exchange-connected host, stop older workers,
   install/build, and start `--ui-only` against a separate ledger. Validate
   actual candles through the same HTTP origin the browser uses; inspect
   status, Content-Type and body if the external proxy returns HTML.
2. Reconcile prices, historical bars, exact trade aggregation, footprint
   totals, tape, DOM, iceberg detection and whale orders against their real
   sources. Exercise disconnect/reconnect and venue throttling.
3. Validate signal/log timing and audible alerts with controlled observations;
   verify sweep, quant, GEX and manual risk inputs and failure states.
4. Have the sole authorized execution host validate MT5 account/trading
   interlocks, canonical risk policy, reconciliation/idempotency, and any
   intended order lifecycle. Arena has no execution rights.

Until that evidence exists, the correct status is **partially verified,
not ready for live use**, even if the fixture-backed CI is green.

## Running the browser suite

```sh
python -m pip install -r liquidation_terminal/requirements.txt pytest
npm ci
npm run terminal:build
npx playwright install --with-deps chromium
npm run terminal:test:ui
python -m pytest liquidation_terminal/tests -q
npm run terminal:test:browser
```

The suite owns port 3061 and requires it to be free. On this sandbox, the
locally supplied Chromium binary/libraries were selected with
`TERMINAL_CHROMIUM_PATH` and `LD_LIBRARY_PATH`, and the virtualenv Python with
`TERMINAL_PYTHON`. Those are test-runner options, not production data modes.
GitHub CI installs its matching Playwright Chromium instead.

Installed review tools, exact revisions and integration limitations are listed
in `.agents/skills/INSTALLED_REVIEW_TOOLS.md`.
