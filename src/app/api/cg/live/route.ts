import { NextRequest, NextResponse } from "next/server";
import { knownSym, gateReject } from "@/lib/cg/sym-gate";
import { getLivePrice, TTL } from "@/lib/live/server-price";
import { readSymParam } from "@/lib/cg/params";

export const dynamic = "force-dynamic";

/**
 * GET /api/cg/live?sym=BTC — fast-fallback REST price.
 *
 * Primary live price is the browser WebSocket (fstream.binance.com
 * bookTicker, real-time). This route is tier 1 of the ladder for clients
 * whose browser cannot hold the WS (geo-block, strict proxies): the SERVER
 * polls Binance USDT-M futures bookTicker — the exact instrument
 * (Binance_<SYM>USDT perp) that leads every Coinglass aggregate in this
 * terminal — with a 250 ms shared TTL, so every tab/agent sees the same
 * sub-second price without hammering upstream (weight 2 per refresh).
 *
 * Tier 2 fallback: Coinglass m1 forming-candle close (the old /api/cg/ticker
 * source). The response always names its source — no silent mixing.
 *
 * Every curated perp (crypto + TradFi plain names) is a member since
 * 2026-11-12 — the fapi bookTicker path is identical; a curated symbol
 * outside the legacy registry gets an honest error when fapi itself fails
 * (no Coinglass fallback outside the registry).
 *
 * The cache lives in src/lib/live/server-price.ts so the scanner lanes
 * (liq clusters, whale walls) anchor to the very same price.
 */

export async function GET(req: NextRequest) {
  const sym = readSymParam(req.nextUrl.searchParams, "BTC");
  if (!(await knownSym(sym))) {
    return NextResponse.json({ ok: false, error: gateReject(sym) }, { status: 400 });
  }
  const e = await getLivePrice(sym);
  const ok = e.price != null;
  return NextResponse.json({
    ok,
    sym,
    price: e.price,
    bid: e.bid,
    ask: e.ask,
    source: e.source,
    fetchedAt: e.at,
    ageMs: Math.max(0, Date.now() - e.at),
    stale: !ok,
    ...(e.fapiErr ? { fapiErr: e.fapiErr } : {}),
    ...(e.err ? { error: e.err } : {}),
    ttlMs: TTL,
  });
}
