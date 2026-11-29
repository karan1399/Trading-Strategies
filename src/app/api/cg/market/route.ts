import { NextRequest, NextResponse } from "next/server";
import { buildMarketSnapshot } from "@/lib/cg/market";
import { anyTerminalSym, knownSym } from "@/lib/cg/sym-gate";
import { markViewed } from "@/lib/cg/scan";
import { readSymParam } from "@/lib/cg/params";

export const dynamic = "force-dynamic";

/**
 * GET /api/cg/market?sym=BTC
 *
 * The Overview tab data: live price, auction VAL/POC/VAH (session · day ·
 * month), Fib-prime EMA 13/89/233, RSI(14) — m15/h1/h4/d1 — and day-anchored
 * VWAP ±1σ/2σ/3σ (UTC day open anchor, timezone-independent).
 */
export async function GET(req: NextRequest) {
  const sym = readSymParam(req.nextUrl.searchParams, "BTC");
  if (!(await anyTerminalSym(sym))) {
    return NextResponse.json({ ok: false, error: `unknown asset ${sym}` }, { status: 400 });
  }
  markViewed(sym); // priority continuity: keep the viewed asset on the hot scan lane
  // classic instruments pass the terminal gate but have no perp/spot kline
  // history — the classic route owns them; degrade honestly, never 502.
  if (!(await knownSym(sym))) {
    return NextResponse.json({
      ok: true,
      supported: false,
      sym,
      reason: "Market overview requires an exchange-listed instrument (classic instruments use /api/cg/classic)",
      updatedAt: Date.now(),
    });
  }
  try {
    const snap = await buildMarketSnapshot(sym);
    return NextResponse.json(snap);
  } catch (e) {
    return NextResponse.json({ ok: false, error: e instanceof Error ? e.message : "fetch failed" }, { status: 502 });
  }
}
