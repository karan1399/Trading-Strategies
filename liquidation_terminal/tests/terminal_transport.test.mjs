import assert from "node:assert/strict";
import test from "node:test";
import { fetchTerminal, isEngineSnapshotFresh, sameChartQuery, shouldSyncBrowserZ2 } from "../ui/src/services/terminalApi.ts";
import { RealtimeBook, isNewAggregateTrade, scaleDepthLevels, spotFallbackPriceScale, visionWsSymbol } from "../ui/src/utils/realtimeBook.ts";
import { resolveLayoutDefault, sanitizeLayoutSnapshot } from "../ui/src/utils/layoutSanitizer.ts";

test("chart response identity includes timeframe, range, model and mode", () => {
  const query = { sym: "BTC", tf: "15m", win: "7d", model: 1, mode: "coin" };
  assert.equal(sameChartQuery(query, { ...query }), true);
  for (const [key, value] of Object.entries({ sym: "ETH", tf: "1h", win: "30d", model: 2, mode: "pair" })) {
    assert.equal(sameChartQuery(query, { ...query, [key]: value }), false);
  }
});

test("a fresh HTTP response cannot make an old engine snapshot current", () => {
  const now = Date.parse("2026-12-17T12:01:01Z");
  assert.equal(isEngineSnapshotFresh("2026-12-17T12:00:00Z", now), false);
  assert.equal(isEngineSnapshotFresh("2026-12-17T17:31:00+05:30", now), true);
  assert.equal(isEngineSnapshotFresh("2026-12-17T12:02:00Z", now), false);
  assert.equal(isEngineSnapshotFresh(null, now), false);
});

test("browser Z2 posts are only needed for the legacy writer", () => {
  assert.equal(shouldSyncBrowserZ2("backend", 25), false);
  assert.equal(shouldSyncBrowserZ2("legacy", 25), true);
  assert.equal(shouldSyncBrowserZ2(undefined, 0), false);
});

test("book deltas replace exact levels without erasing neighbours in the same bin", () => {
  const book = new RealtimeBook();
  book.update([[100, 2], [101, 3]], [[102, 1]]);
  const bin = () => 100;
  assert.equal(book.buckets(bin).get("buy:100"), 503);
  book.update([[100, 4]], [], 1, false);
  assert.equal(book.buckets(bin).get("buy:100"), 703);
  book.update([[100, 0]], [], 1, false);
  assert.equal(book.buckets(bin).get("buy:100"), 303);
  assert.equal(book.buckets(bin).get("sell:100"), 102);
  book.update([[105, 2]], [], .5, true);
  assert.deepEqual([...book.buckets(bin)], [["buy:100", 105]]);
  book.update([[NaN, 5], [105, -3], [105, Infinity]], [], 1, false);
  assert.equal(book.buckets(bin).get("buy:100"), 105);
});

test("aggregate IDs reject duplicate or out-of-order trades, including same-ms legitimate prints", () => {
  assert.equal(isNewAggregateTrade(50, 1000, 50, 1000), false);
  assert.equal(isNewAggregateTrade(49, 1001, 50, 1000), false);
  assert.equal(isNewAggregateTrade(51, 1000, 50, 1000), true);
  assert.equal(isNewAggregateTrade(0, 999, 0, 1000), false);
  assert.equal(isNewAggregateTrade(51, NaN, 50, 1000), false);
});

test("API rejects HTTP, application and malformed errors and accepts marked stale data", async (t) => {
  const original = globalThis.fetch;
  t.after(() => { globalThis.fetch = original; });
  for (const [status, payload] of [[502, { ok: false, error: "offline" }], [200, { ok: false }], [200, null]]) {
    globalThis.fetch = async () => new Response(JSON.stringify(payload), { status });
    await assert.rejects(fetchTerminal("/test"));
  }
  globalThis.fetch = async () => new Response(JSON.stringify({ ok: true, stale: true }));
  assert.equal((await (await fetchTerminal("/test")).json()).stale, true);
});

test("API deadline covers a stalled response body and propagates caller cancellation", async (t) => {
  const original = globalThis.fetch;
  t.after(() => { globalThis.fetch = original; });
  globalThis.fetch = async (_url, { signal }) => ({
    ok: true, status: 200,
    json: () => new Promise((_resolve, reject) => {
      if (signal.aborted) reject(new DOMException("Aborted", "AbortError"));
      else signal.addEventListener("abort", () => reject(new DOMException("Aborted", "AbortError")), { once: true });
    }),
  });
  await assert.rejects(fetchTerminal("/slow", {}, 10), { name: "AbortError" });
  const controller = new AbortController();
  const pending = fetchTerminal("/slow", { signal: controller.signal });
  controller.abort();
  await assert.rejects(pending, { name: "AbortError" });
});

test("HTML proxy errors have actionable diagnostics, not raw JSON parser exceptions", async (t) => {
  const original = globalThis.fetch;
  t.after(() => { globalThis.fetch = original; });
  globalThis.fetch = async () => new Response('<!DOCTYPE html><title>Gateway error</title>', { status: 502, headers: { 'Content-Type': 'text/html' } });
  await assert.rejects(fetchTerminal('/api/liq/chart'), /non-JSON response \(HTTP 502\).*server or preview proxy/);
});

test("transport health records failures and stale data and clears after recovery", async (t) => {
  const { getApiIssues, reportApiHealth, subscribeApiHealth } = await import('../ui/src/services/terminalApi.ts');
  const original = globalThis.fetch;
  t.after(() => { globalThis.fetch = original; reportApiHealth('/api/liq/test'); });
  let notifications = 0;
  const unsubscribe = subscribeApiHealth(() => notifications++);
  t.after(unsubscribe);
  globalThis.fetch = async () => new Response(JSON.stringify({ ok: false, error: 'upstream offline' }), { status: 502 });
  await assert.rejects(fetchTerminal('/api/liq/test?sym=BTC'));
  assert.equal(getApiIssues().find(i => i.endpoint === '/api/liq/test').message, 'upstream offline');
  globalThis.fetch = async () => new Response(JSON.stringify({ ok: true, stale: true }));
  await fetchTerminal('/api/liq/test');
  assert.match(getApiIssues().find(i => i.endpoint === '/api/liq/test').message, /Cached response/);
  globalThis.fetch = async () => new Response(JSON.stringify({ ok: true }));
  await fetchTerminal('/api/liq/test');
  assert.equal(getApiIssues().some(i => i.endpoint === '/api/liq/test'), false);
  assert.equal(notifications, 3);
});

test('partial coverage stays degraded and unavailable coverage is not accepted as zero activity', async (t) => {
  const { getApiIssues, reportApiHealth } = await import('../ui/src/services/terminalApi.ts');
  const original = globalThis.fetch;
  t.after(() => { globalThis.fetch = original; reportApiHealth('/api/liq/coverage-test'); });
  const response = data => ({ ok: true, status: 200, json: async () => data });
  globalThis.fetch = async () => response({ok: true, available: true, degraded: true, reason: 'Partial upstream coverage', sourceHealth: {}});
  await fetchTerminal('/api/liq/coverage-test');
  assert.match(getApiIssues().find(x => x.endpoint.endsWith('coverage-test')).message, /Partial/);
  globalThis.fetch = async () => response({ok: true, available: false, sourceHealth: {}, reason: 'Market feed unavailable'});
  await assert.rejects(fetchTerminal('/api/liq/coverage-test'), /unavailable/);
  globalThis.fetch = async () => response({ok: true, available: false, supported: false, reason: 'OTC: not supported'});
  await fetchTerminal('/api/liq/coverage-test');
  assert.equal(getApiIssues().some(x => x.endpoint.endsWith('coverage-test')), false);
});

test("Spot WebSocket fallback scales 1000x perpetual symbols while preserving USD notional", () => {
  for (const bsym of ["1000pepeusdt", "1000shibusdt", "1000bonkusdt", "1000flokiusdt"]) {
    const vsym = visionWsSymbol(bsym);
    assert.equal(vsym, bsym.slice(4));
    assert.deepEqual(spotFallbackPriceScale(bsym, vsym, false), { pxMult: 1, qtyMult: 1 });
    const { pxMult, qtyMult } = spotFallbackPriceScale(bsym, vsym, true);
    assert.equal(pxMult, 1000);
    assert.equal(qtyMult, 0.001);
    const scaled = scaleDepthLevels([["0.0000125", "4000000"]], pxMult, qtyMult);
    assert.equal(scaled.length, 1);
    assert.ok(Math.abs(scaled[0][0] - 0.0125) < 1e-9);
    assert.ok(Math.abs(scaled[0][1] - 4000) < 1e-9);
    assert.ok(Math.abs(scaled[0][0] * scaled[0][1] - 50) < 1e-6);
  }
  assert.equal(visionWsSymbol("xauusdt"), "paxgusdt");
  assert.deepEqual(spotFallbackPriceScale("xauusdt", "paxgusdt", true), { pxMult: 1, qtyMult: 1 });
  assert.deepEqual(spotFallbackPriceScale("btcusdt", "btcusdt", true), { pxMult: 1, qtyMult: 1 });
});

test("layout persistence rejects corrupt, non-finite, and out-of-enum localStorage values", () => {
  assert.deepEqual(sanitizeLayoutSnapshot(null), {});
  assert.deepEqual(sanitizeLayoutSnapshot(["bad"]), {});
  assert.deepEqual(sanitizeLayoutSnapshot("corrupt"), {});
  const corrupt = sanitizeLayoutSnapshot({
    sym: "btc;drop",
    tf: "3m",
    win: "999d",
    model: 99,
    chartType: 42,
    fpTickMult: NaN,
    showGex: "yes",
    zenMode: true,
  });
  assert.equal(resolveLayoutDefault("BTC", "sym", corrupt), "BTC");
  assert.equal(resolveLayoutDefault("15m", "tf", corrupt), "15m");
  assert.equal(resolveLayoutDefault("7d", "win", corrupt), "7d");
  assert.equal(resolveLayoutDefault(1, "model", corrupt), 1);
  assert.equal(resolveLayoutDefault("candles", "chartType", corrupt), "candles");
  assert.equal(resolveLayoutDefault(0, "fpTickMult", corrupt), 0);
  assert.equal(resolveLayoutDefault(false, "showGex", corrupt), false);
  assert.equal(resolveLayoutDefault(false, "zenMode", corrupt), true);
  assert.equal(resolveLayoutDefault("BTC", "sym", { sym: "sol" }), "SOL");
  assert.equal(resolveLayoutDefault(0, "fpTickMult", { fpTickMult: 2 }), 2);
});

test("preview proxy wrapped 200 JSON with upstreamStatus=502 surfaces structured backend error instead of HTML 502", async (t) => {
  const original = globalThis.fetch;
  t.after(() => { globalThis.fetch = original; });
  globalThis.fetch = async () => new Response(
    JSON.stringify({ ok: false, upstreamStatus: 502, error: "All order-book venues failed for SOL" }),
    { status: 200, headers: { "Content-Type": "application/json" } },
  );
  await assert.rejects(fetchTerminal("/api/liq/dom?sym=SOL"), /All order-book venues failed for SOL/);

  globalThis.fetch = async () => new Response(
    JSON.stringify({ ok: false, upstreamStatus: 502 }),
    { status: 200, headers: { "Content-Type": "application/json" } },
  );
  await assert.rejects(fetchTerminal("/api/liq/dom?sym=SOL"), /Terminal request failed \(HTTP 502\)/);
});

test("transient GET TypeError retries once silently without tripping degraded banner, while POST never retries", async (t) => {
  const { getApiIssues, reportApiHealth } = await import("../ui/src/services/terminalApi.ts");
  const original = globalThis.fetch;
  t.after(() => {
    globalThis.fetch = original;
    reportApiHealth("/api/liq/spike-feed");
    reportApiHealth("/api/liq/live-engine/toggle");
  });

  let calls = 0;
  globalThis.fetch = async () => {
    calls++;
    if (calls === 1) throw new TypeError("Failed to fetch");
    return new Response(JSON.stringify({ ok: true }), { status: 200 });
  };
  const okResp = await fetchTerminal("/api/liq/spike-feed?sym=SPY");
  assert.equal((await okResp.json()).ok, true);
  assert.equal(calls, 2);
  assert.equal(getApiIssues().some((i) => i.endpoint === "/api/liq/spike-feed"), false);

  let postCalls = 0;
  globalThis.fetch = async () => {
    postCalls++;
    throw new TypeError("Failed to fetch");
  };
  await assert.rejects(
    fetchTerminal("/api/liq/live-engine/toggle", { method: "POST", body: "{}" }),
    /Failed to fetch/,
  );
  assert.equal(postCalls, 1);
  assert.equal(getApiIssues().find((i) => i.endpoint === "/api/liq/live-engine/toggle")?.message, "Failed to fetch");

  globalThis.fetch = async () => new Response(
    JSON.stringify({ ok: true, stale: true, degraded: true, reason: "No live kline venue available for CHINA50" }),
    { status: 200, headers: { "Content-Type": "application/json" } },
  );
  await fetchTerminal("/api/liq/spike-feed?sym=CHINA50", {}, 22_000, false);
  assert.equal(getApiIssues().some((i) => i.endpoint === "/api/liq/spike-feed"), false);
});


