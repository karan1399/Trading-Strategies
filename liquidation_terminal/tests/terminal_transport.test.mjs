import assert from "node:assert/strict";
import test from "node:test";
import { fetchTerminal, sameChartQuery } from "../ui/src/services/terminalApi.ts";
import { RealtimeBook, isNewAggregateTrade } from "../ui/src/utils/realtimeBook.ts";

test("chart response identity includes timeframe, range, model and mode", () => {
  const query = { sym: "BTC", tf: "15m", win: "7d", model: 1, mode: "coin" };
  assert.equal(sameChartQuery(query, { ...query }), true);
  for (const [key, value] of Object.entries({ sym: "ETH", tf: "1h", win: "30d", model: 2, mode: "pair" })) {
    assert.equal(sameChartQuery(query, { ...query, [key]: value }), false);
  }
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
