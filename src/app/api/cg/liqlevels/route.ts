import { readFile } from "node:fs/promises";
import { join } from "node:path";
import { NextRequest, NextResponse } from "next/server";
import { cgGet } from "@/lib/cg/client";
import { buildLiqModel, fetchLiqVenuePayload, liqStats, type LiqModel, type RawLiqLevel, type RawLiqPayload } from "@/lib/cg/liq-model";
import { leadInstr, liqVenues, symDecs } from "@/lib/cg/assets";
import { anyTerminalSym, knownSym } from "@/lib/cg/sym-gate";
import { readSymParam } from "@/lib/cg/params";
import { getLivePrice } from "@/lib/live/server-price";
import { fetchBinCandles } from "@/lib/cg/fallbacks";
import { BoundedMap } from "@/lib/cg/bounded";
import { resolveDataRoot, rowsOf } from "@/lib/cg/store";
import type { LiquidationLevel } from "@/lib/cg/types";

export const dynamic = "force-dynamic";

const FRESH_MS = 60_000;
const STALE_MS = 5 * 60_000;
const RETRY_MS = 15_000;

interface Snapshot {
  at: number;
  model: LiqModel;
  perVenue: Record<string, number>;
  venues: string[];
  /** true ONLY when a venue that carries this symbol's data is not responding
   *  (regression vs. what has served before, or a real fetch failure). A
   *  configured venue that never lists the symbol is an expected absence —
   *  it is NOT partial coverage (live: Bitget/Hyperliquid miss on many alts,
   *  candidate sets are intentionally superset). */
  partial: boolean;
  /** venues that failed with a real error (named in the UI) */
  failedVenues?: string[];
  /** venue → range actually served (differs from the requested range when the combo 40001'd upstream) */
  rangeFallback?: Record<string, string>;
  fromDisk?: boolean;
}

const snapshots = new BoundedMap<Snapshot>(32);
const failures = new BoundedMap<{ at: number; error: string }>(32);
const pending = new Map<string, Promise<Snapshot>>();
/** sym → venue names that have EVER served usable data for it (bounded).
 *  Learns from live responses: once a venue has served a symbol, its later
 *  absence is a coverage regression worth flagging; a venue that has never
 *  served it and returns no-data simply does not list the pair. */
const servedEver = new BoundedMap<Set<string>>(64);
/** rejection from a venue that does not carry the symbol at all (the range
 *  ladder exhausted every range with no-data) — expected absence, not failure */
const NO_DATA_RE = /^no usable liquidation snapshot/;

async function loadSnapshotFromDisk(sym: string, range: string, limit: number): Promise<Snapshot | null> {
  try {
    const root = resolveDataRoot();
    const fileNames = sym === "BTC" ? [`liqlevels_${range}.jsonl`, `liqlevels_BTC_${range}.jsonl`] : [`liqlevels_${sym}_${range}.jsonl`];
    if (range !== "3d") {
      fileNames.push(...(sym === "BTC" ? ["liqlevels_3d.jsonl", "liqlevels_BTC_3d.jsonl"] : [`liqlevels_${sym}_3d.jsonl`]));
    }
    type ArchivedLevel = { at: number; v: string; p: number; s: number; l2: string; side: number };
    const rows: ArchivedLevel[] = [];
    for (const name of fileNames) {
      const raw = await readFile(/* turbopackIgnore: true */ join(root, name), "utf8").catch(() => "");
      for (const line of raw.trim().split("\n")) {
        if (!line) continue;
        try {
          const row = JSON.parse(line) as ArchivedLevel;
          if (row && row.at > 0 && row.p > 0 && row.s > 0 && typeof row.v === "string") rows.push(row);
        } catch { /* skip a partial or malformed archive line */ }
      }
    }
    const at = rows.reduce((latest, row) => Math.max(latest, row.at), 0);
    if (!at) return null;

    const venuesMap = new Map<string, RawLiqLevel[]>();
    for (const r of rows) {
      if (r.at !== at) continue;
      const vName = r.v.split("_")[0] || "Aggregated";
      if (!venuesMap.has(vName)) venuesMap.set(vName, []);
      const levels = venuesMap.get(vName)!;
      if (levels.length >= limit) continue;
      levels.push({
        price: Number(r.p),
        size: Number(r.s),
        level2: r.l2,
        side: r.side,
        beginDate: Math.floor(r.at / 1000),
      });
    }

    const archived = rowsOf(`kline:${leadInstr(sym)}:m15`, (b: { t: number }) => String(b.t)) as Awaited<ReturnType<typeof fetchBinCandles>>;
    let candles = archived.filter((b) => b.t <= at && b.t >= at - 25 * 3_600_000).sort((a, b) => a.t - b.t).slice(-100);
    if (candles.length < 10) candles = await fetchBinCandles(sym, "15m", 100, undefined, undefined, at).catch(() => []);
    if (candles.length < 10 && archived.length >= 10) candles = archived.slice(-100);
    if (candles.length < 10) return null;
    const prices: RawLiqPayload["prices"] = candles.map((b) => [Math.floor(b.t / 1000), b.o, b.h, b.l, b.c, b.v]);

    const available: { name: string; payload: RawLiqPayload }[] = [];
    const perVenue: Record<string, number> = {};
    for (const [vName, data] of venuesMap.entries()) {
      available.push({ name: vName, payload: { prices, data } });
      perVenue[vName] = data.length;
    }
    const model = buildLiqModel(available);
    if (!model) return null;
    // on-disk snapshots replay the venues that were live at capture — an
    // honest full-coverage archive is NOT partial coverage (the old blanket
    // `partial: true` here made every disk-serve render the red-flag warning)
    return {
      at,
      model,
      perVenue,
      venues: Array.from(venuesMap.keys()),
      partial: false,
      fromDisk: true,
    };
  } catch (err) {
    console.error("[liqlevels] loadSnapshotFromDisk error for", sym, err);
    return null;
  }
}

async function loadSnapshot(sym: string, range: string, limit: number): Promise<Snapshot> {
  const requested = liqVenues(sym);
  const results = await Promise.allSettled(requested.map(async (venue, i) => {
    if (i > 0) await new Promise((r) => setTimeout(r, i * 50));
    // Per-venue range ladder: an upstream 40001 on an individual
    // (symbol, range) combo (live-verified: Hyperliquid BTC 3d on
    // 2026-11-21, while HL BTC 7d/ETH 3d/SOL 3d served fine) must not
    // drop the venue from the aggregate. fetchLiqVenuePayload retries the
    // wider ranges before giving up; real failures (429/network) rethrow
    // and keep their original semantics.
    const { payload, rangeUsed } = await fetchLiqVenuePayload(cgGet, venue.key, range, limit);
    return { name: venue.name, payload, rangeUsed };
  }));
  const available = results.flatMap((result) => (result.status === "fulfilled" ? [result.value] : []));
  let model = buildLiqModel(available);
  if (!model) {
    // Upstream throttled or returned no data — fall back to local on-disk series
    const diskSnapshot = (await loadSnapshotFromDisk(sym, range, limit)) ?? (range !== "3d" ? await loadSnapshotFromDisk(sym, "3d", limit) : null);
    if (diskSnapshot) return diskSnapshot;

    const throttled = results.some((r) => r.status === "rejected" && String(r.reason).includes("429"));
    throw new Error(throttled
      ? "Coinglass is rate limiting liquidation data. Try again shortly."
      : "Coinglass did not return a usable liquidation snapshot. Try again shortly.");
  }
  const perVenue = Object.fromEntries(requested.map((v) => [v.name, 0]));
  const rangeFallback: Record<string, string> = {};
  for (const venue of available) {
    perVenue[venue.name] = venue.payload.data.length;
    if (venue.rangeUsed !== range) rangeFallback[venue.name] = venue.rangeUsed;
  }
  // ---- evidence-based coverage semantics (2026-11-21 fix) ----
  // A configured venue that is missing from `available` is only a REGRESSION
  // (partial coverage) when it has served this symbol before or it failed
  // with a real error (429/network). A venue that exhausted the range ladder
  // with no-data has simply never listed the pair — expected absence, the
  // candidate sets are intentionally superset (live: Bitget/Hyperliquid miss
  // on many alts; metals run Binance/OKX/Bybit/Bitget/Gate).
  const known = servedEver.get(sym) ?? new Set<string>();
  for (const venue of available) known.add(venue.name);
  servedEver.set(sym, known);
  const failedVenues: string[] = [];
  requested.forEach((venue, i) => {
    if (available.some((a) => a.name === venue.name)) return;
    const r = results[i];
    const realFailure = r.status === "rejected" && !NO_DATA_RE.test(String(r.reason ?? ""));
    if (realFailure || known.has(venue.name)) failedVenues.push(venue.name);
  });
  return {
    at: Date.now(), model, perVenue, venues: available.map((v) => v.name),
    partial: failedVenues.length > 0,
    ...(failedVenues.length ? { failedVenues } : {}),
    ...(Object.keys(rangeFallback).length ? { rangeFallback } : {}),
  };
}

function refreshSnapshot(key: string, sym: string, range: string, limit: number) {
  const current = pending.get(key);
  if (current) return current;
  const refresh = loadSnapshot(sym, range, limit)
    .then((snapshot) => {
      snapshots.set(key, snapshot);
      return snapshot;
    })
    .catch((error: Error) => {
      failures.set(key, { at: Date.now(), error: error.message });
      throw error;
    })
    .finally(() => pending.delete(key));
  pending.set(key, refresh);
  return refresh;
}

async function referencePrice(sym: string): Promise<number | null> {
  // The snapshot has a candle close to fall back on if the quote is slow.
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    return await Promise.race([
      getLivePrice(sym).then((quote) => quote.price, () => null),
      new Promise<null>((resolve) => { timer = setTimeout(() => resolve(null), 1500); }),
    ]);
  } finally {
    clearTimeout(timer);
  }
}

export async function GET(req: NextRequest) {
  const sp = req.nextUrl.searchParams;
  const sym = readSymParam(sp, "BTC");
  if (!(await anyTerminalSym(sym))) {
    return NextResponse.json({ ok: false, error: "unknown asset " + sym }, { status: 400 });
  }
  const rangeRaw = sp.get("range") ?? "3d";
  const range = ["3d", "7d", "14d", "30d"].includes(rangeRaw) ? rangeRaw : "3d";
  const lvR = Math.min(Math.max(Number(sp.get("lvR") ?? 4) || 4, 1), 8);
  const limit = Math.max(1, Math.min(Math.floor(Number(sp.get("limit") ?? 4000) || 4000), 6000));
  if (!(await knownSym(sym))) {
    return NextResponse.json({
      ok: true, supported: false, sym, range, lvR, venues: [], perVenue: {}, stats: null,
      livePrice: await referencePrice(sym),
      reason: "Coinglass estimated liquidation clusters apply only to multi-venue perpetual futures",
      updatedAt: Date.now(),
    });
  }

  const key = [sym, range, limit].join("|");
  let snapshot = snapshots.get(key);
  const now = Date.now();
  const failure = failures.get(key);
  let stale = false;
  try {
    if (!snapshot || now - snapshot.at >= (snapshot.partial ? RETRY_MS : FRESH_MS)) {
      if (failure && now - failure.at < RETRY_MS) throw new Error(failure.error);
      snapshot = await refreshSnapshot(key, sym, range, limit);
    }
  } catch (error) {
    // If we have an existing snapshot (even if older than STALE_MS), serve it as stale
    // rather than throwing a hard 503 error. Only throw 503 if no snapshot exists at all.
    if (!snapshot) {
      snapshot = (await loadSnapshotFromDisk(sym, range, limit).catch(() => null)) ?? undefined;
      if (!snapshot && range !== "3d") {
        snapshot = (await loadSnapshotFromDisk(sym, "3d", limit).catch(() => null)) ?? undefined;
      }
      if (!snapshot) {
        return NextResponse.json(
          { ok: false, sym, range, lvR, error: error instanceof Error ? error.message : "Liquidation data unavailable" },
          { status: 503, headers: { "Retry-After": String(RETRY_MS / 1000) } },
        );
      }
    }
    stale = true;
  }
  const livePrice = await referencePrice(sym);
  const stats = liqStats(snapshot.model, lvR, {
    livePrice,
    priceDecs: symDecs(sym, livePrice ?? snapshot.model.c.at(-1) ?? null),
  });
  return NextResponse.json({
    ok: true, supported: true, sym, range, lvR,
    venues: snapshot.venues, perVenue: snapshot.perVenue, stats, livePrice,
    ...(snapshot.rangeFallback ? { rangeFallback: snapshot.rangeFallback } : {}),
    ...(snapshot.failedVenues ? { failedVenues: snapshot.failedVenues } : {}),
    stale: stale || snapshot.fromDisk === true || Date.now() - snapshot.at >= STALE_MS,
    partial: snapshot.partial, updatedAt: snapshot.at,
  });
}

export type { LiquidationLevel };
