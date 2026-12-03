import { useTerminalStore } from "../store/terminalStore";
import { ASSET_META, FpBarEntry, LiqTapeEvent, RADAR_PACK_OPTIONS, SweepZonePrediction } from "../types/terminal";
import { binPriceHalfUp, computeLadderAnalytics, computeLiveZoneCountdownSec, fmtPx, fmtReverseTimer, fmtUsd, niceIcebergStep, tfToSeconds } from "../utils/formatters";
import { notifyBrowserSweep, playSweepRadarChime } from "./audioAlerts";

const OKX_CTVAL_FALLBACK: Record<string, number> = {
  BTC: 0.01, ETH: 0.1, SOL: 1, XRP: 100, DOGE: 1000, ADA: 100,
  XAU: 0.001, XAG: 1, INJ: 1, SUI: 1, AVAX: 1, LINK: 1, BNB: 0.01,
  LTC: 1, DOT: 1, UNI: 1, AAVE: 0.1, BCH: 0.1, NEAR: 10, XLM: 100,
  TRX: 1000, HYPE: 1, ZEC: 0.1, TAO: 0.01, APT: 1, ARB: 10, OP: 1,
  TIA: 1, SEI: 10, HBAR: 100, WLD: 1, ENA: 10, PENDLE: 1, RENDER: 1,
  ONDO: 10, WIF: 10, TRUMP: 1, PAXG: 0.01,
  "1000PEPE": 10000, "1000SHIB": 1000, "1000BONK": 100,
};

export interface ChartSyncHooks {
  onChartPayload: (d: any, fit: boolean) => void;
  onLiveCandle: (c: { time: number; open: number; high: number; low: number; close: number }) => void;
  onEngineOrPinChanged: () => void;
  onRedrawOverlay: () => void;
}

let _chartHooks: ChartSyncHooks | null = null;
export function registerChartHooks(hooks: ChartSyncHooks | null) {
  _chartHooks = hooks;
}

export const liveLadderMap = new Map<number, { bid: number; ask: number }>();
export const liveLadderStats = {
  barTs: 0,
  delta: 0,
  minDelta: 0,
  maxDelta: 0,
  seededBarTs: 0,
  lastAggId: 0,
  lastTradeTsMs: 0,
};
interface BufferedAggPrint {
  a: number;
  T: number;
  p: number;
  q: number;
  m: boolean;
}
let pendingWsAggTrades: BufferedAggPrint[] = [];
let liveBarTs = 0;
let formingBar: { time: number; open: number; high: number; low: number; close: number } | null = null;
let liveRafPending = false;
let overlayRafPending = false;
let lastAggTradeMs = 0;
let wsTickTimer = 0;
let wsBoundKey = "";

function resetFormingLadderForBar(barSec: number, seedFromStore = true) {
  liveBarTs = barSec;
  liveLadderMap.clear();
  liveLadderStats.barTs = barSec;
  liveLadderStats.delta = 0;
  liveLadderStats.minDelta = 0;
  liveLadderStats.maxDelta = 0;
  if (!seedFromStore || !(barSec > 0)) return;
  const s = useTerminalStore.getState();
  const entry = s.fpData?.bars?.[String(barSec)];
  const tick = s.fpData?.fpTick || s.liveFpTick || 0.05;
  if (entry?.rows?.length && tick > 0) {
    for (const [px, b, a] of entry.rows) {
      const rpx = binPriceHalfUp(Number(px), tick, 6);
      const cell = liveLadderMap.get(rpx) || { bid: 0, ask: 0 };
      cell.bid += Number(b || 0);
      cell.ask += Number(a || 0);
      liveLadderMap.set(rpx, cell);
    }
    liveLadderStats.delta = Number(entry.delta || 0);
    liveLadderStats.minDelta = Math.min(0, Number(entry.minDelta ?? liveLadderStats.delta), liveLadderStats.delta);
    liveLadderStats.maxDelta = Math.max(0, Number(entry.maxDelta ?? liveLadderStats.delta), liveLadderStats.delta);
  }
}

function applyPrintToLiveLadder(px: number, qty: number, isBuyerMaker: boolean, tick: number) {
  const rpx = binPriceHalfUp(px, tick, 6);
  const cell = liveLadderMap.get(rpx) || { bid: 0, ask: 0 };
  if (isBuyerMaker) {
    cell.bid += qty;
    liveLadderStats.delta -= qty;
  } else {
    cell.ask += qty;
    liveLadderStats.delta += qty;
  }
  if (liveLadderStats.delta < liveLadderStats.minDelta) liveLadderStats.minDelta = liveLadderStats.delta;
  if (liveLadderStats.delta > liveLadderStats.maxDelta) liveLadderStats.maxDelta = liveLadderStats.delta;
  liveLadderMap.set(rpx, cell);
}

function seedFormingLadderFromRest(j: any, tf: string) {
  const tfSec = tfToSeconds(tf);
  const nowBucket = Math.floor(Date.now() / 1000 / tfSec) * tfSec;
  const targetTs = Number(j.formingBarTs || nowBucket);
  if (!(targetTs > 0) || targetTs < nowBucket - tfSec) return;

  const tick = Number(j.fpTick) > 0 ? Number(j.fpTick) : (useTerminalStore.getState().liveFpTick || 0.05);
  const entry: FpBarEntry | undefined = j.bars?.[String(targetTs)];

  liveBarTs = targetTs;
  liveLadderMap.clear();
  liveLadderStats.barTs = targetTs;
  liveLadderStats.seededBarTs = targetTs;
  liveLadderStats.delta = 0;
  liveLadderStats.minDelta = 0;
  liveLadderStats.maxDelta = 0;

  if (entry?.rows?.length) {
    for (const [px, b, a] of entry.rows) {
      const rpx = binPriceHalfUp(Number(px), tick, 6);
      const cell = liveLadderMap.get(rpx) || { bid: 0, ask: 0 };
      cell.bid += Number(b || 0);
      cell.ask += Number(a || 0);
      liveLadderMap.set(rpx, cell);
    }
    liveLadderStats.delta = Number(entry.delta || 0);
    liveLadderStats.minDelta = Math.min(0, Number(entry.minDelta ?? liveLadderStats.delta), liveLadderStats.delta);
    liveLadderStats.maxDelta = Math.max(0, Number(entry.maxDelta ?? liveLadderStats.delta), liveLadderStats.delta);
  }

  const fenceAggId = Number(j.lastAggId || 0);
  const fenceTsMs = Number(j.lastTradeTsMs || 0);
  liveLadderStats.lastAggId = Math.max(liveLadderStats.lastAggId, fenceAggId);
  liveLadderStats.lastTradeTsMs = Math.max(liveLadderStats.lastTradeTsMs, fenceTsMs);

  const barStartMs = targetTs * 1000;
  const barEndMs = (targetTs + tfSec) * 1000;
  pendingWsAggTrades = pendingWsAggTrades.filter((tr) => tr.T >= barStartMs && tr.T < barEndMs + tfSec * 1000);
  for (const tr of pendingWsAggTrades) {
    if (tr.T < barStartMs || tr.T >= barEndMs) continue;
    const isNewer = fenceAggId > 0 ? tr.a > fenceAggId : fenceTsMs > 0 ? tr.T > fenceTsMs : true;
    if (isNewer) {
      applyPrintToLiveLadder(tr.p, tr.q, tr.m, tick);
      if (tr.a > liveLadderStats.lastAggId) liveLadderStats.lastAggId = tr.a;
      if (tr.T > liveLadderStats.lastTradeTsMs) liveLadderStats.lastTradeTsMs = tr.T;
    }
  }
  renderLiveLadderToStore();
}

function scheduleOverlayRedraw() {
  if (overlayRafPending) return;
  overlayRafPending = true;
  requestAnimationFrame(() => {
    overlayRafPending = false;
    _chartHooks?.onRedrawOverlay();
  });
}

function flushLiveCandleRaf() {
  if (liveRafPending || !formingBar) return;
  liveRafPending = true;
  requestAnimationFrame(() => {
    liveRafPending = false;
    if (!formingBar) return;
    const barSnap = { ...formingBar };
    useTerminalStore.setState({ livePrice: barSnap.close, lastCandleOpen: barSnap.open });
    _chartHooks?.onLiveCandle(barSnap);
    useTerminalStore.getState().evaluateLevelHits(barSnap.high, barSnap.low, barSnap.close, barSnap.time);
  });
}

function applyRealtimePriceTick(px: number, expandWick: boolean, barSecOverride?: number) {
  if (!Number.isFinite(px) || px <= 0) return;
  const s = useTerminalStore.getState();
  const tfSec = tfToSeconds(s.tf);
  const nowBucket = barSecOverride ?? Math.floor(Date.now() / 1000 / tfSec) * tfSec;

  if (!formingBar || nowBucket > formingBar.time) {
    formingBar = { time: nowBucket, open: px, high: px, low: px, close: px };
    if (nowBucket !== liveBarTs) resetFormingLadderForBar(nowBucket, true);
  } else {
    formingBar.close = px;
    if (expandWick) {
      if (px > formingBar.high) formingBar.high = px;
      if (px < formingBar.low) formingBar.low = px;
    }
  }
  flushLiveCandleRaf();
}
const liveBookDepth = new Map<string, number>();
const liveTapeBuckets = new Map<string, { t: number; px: number; qty: number; usd: number }[]>();

let chartAbort: AbortController | null = null;
let sigAbort: AbortController | null = null;
let fpAbort: AbortController | null = null;
let confAbort: AbortController | null = null;
let iceAbort: AbortController | null = null;
let whalesAbort: AbortController | null = null;
let domAbort: AbortController | null = null;
let chartSeq = 0;
let lastFpSpanKey = "";

let ws: any = null;
let wsWatchdogTimer = 0;
let lastWsMsgMs = 0;
let bybitWs: WebSocket | null = null;
let bybitPingTimer = 0;
let okxWs: WebSocket | null = null;

export function clearRealtimeBuffers() {
  liveLadderMap.clear();
  liveLadderStats.barTs = 0;
  liveLadderStats.delta = 0;
  liveLadderStats.minDelta = 0;
  liveLadderStats.maxDelta = 0;
  liveLadderStats.seededBarTs = 0;
  liveLadderStats.lastAggId = 0;
  liveLadderStats.lastTradeTsMs = 0;
  pendingWsAggTrades = [];
  liveBarTs = 0;
  liveBookDepth.clear();
  liveTapeBuckets.clear();
  formingBar = null;
  lastAggTradeMs = 0;
  lastFpSpanKey = "";
}

function renderLiveLadderToStore() {
  const s = useTerminalStore.getState();
  const tick = s.fpData?.fpTick || s.liveFpTick || 0.05;
  const ascTuples: [number, number, number][] = Array.from(liveLadderMap.entries())
    .sort((a, b) => a[0] - b[0])
    .map(([px, { bid, ask }]) => [px, bid, ask]);

  if (!ascTuples.length) return;
  const metrics = computeLadderAnalytics(
    ascTuples,
    tick,
    s.livePrice || 0,
    s.fpImbRatio || 3.0,
    3,
    0.70,
    [liveLadderStats.minDelta, liveLadderStats.maxDelta],
  );

  const patch: Record<string, any> = {
    liveDelta: metrics.delta,
    liveMinDelta: metrics.minDelta,
    liveMaxDelta: metrics.maxDelta,
  };

  if (s.showFpDrawer && s.selectedSigIdx < 0 && s.replayBarIdx < 0) {
    const rows = ascTuples
      .slice()
      .reverse()
      .map(([price, bid, ask]) => ({
        price,
        bid,
        ask,
        delta: ask - bid,
        total: bid + ask,
        buyImb: metrics.buyImbSet.has(price),
        sellImb: metrics.sellImbSet.has(price),
        inVa: price >= metrics.val - tick * 0.25 && price <= metrics.vah + tick * 0.25,
      }));
    const finParts: string[] = [];
    if (metrics.zeroTop) finParts.push("FIN TOP (0×)");
    else if (metrics.unfinishedTop) finParts.push("UNFIN TOP");
    if (metrics.zeroBot) finParts.push("FIN BOT (0×)");
    else if (metrics.unfinishedBot) finParts.push("UNFIN BOT");
    patch.ladderView = {
      modeLbl: "LIVE BAR",
      subtitle: `${s.sym} ${s.tf.toUpperCase()} · POC $${fmtPx(metrics.poc)} · step ${tick}`,
      finNote: finParts.length ? finParts.join(" · ") : null,
      pocPrice: metrics.poc,
      vah: metrics.vah,
      val: metrics.val,
      rows,
    };
  }
  useTerminalStore.setState(patch);
}

function pushRealtimeForcePrint(ev: LiqTapeEvent) {
  const s = useTerminalStore.getState();
  const showPrint = ev.sym === s.sym || s.liqTapeScope === "all";
  const sideLbl = ev.side === "short" ? "SHORT LIQ" : "LONG LIQ";
  const tStr = new Date(ev.t).toISOString().slice(11, 19);
  const txt = showPrint ? `${ev.sym} ${sideLbl} ${fmtUsd(ev.usd)} @ ${fmtPx(ev.price)} [${ev.venue.toUpperCase()}] (${tStr})` : null;
  s.addLiqTapeEvents([ev], true, txt);
}

function updateRealtimeDepth(venue: string, bids: [any, any][], asks: [any, any][], ctMult = 1.0, isSnapshot = true) {
  const s = useTerminalStore.getState();
  const refPx = Number(bids?.[0]?.[0] || asks?.[0]?.[0] || s.livePrice || 0);
  if (!(refPx > 0)) return;
  const step = niceIcebergStep(refPx);
  const bkt = (p: number) => binPriceHalfUp(p, step, 8);
  if (isSnapshot) {
    for (const k of Array.from(liveBookDepth.keys())) {
      if (k.startsWith(`${venue}:${s.sym}:`)) liveBookDepth.delete(k);
    }
  }
  for (const [sideKey, arr] of [["buy", bids], ["sell", asks]] as const) {
    for (const row of arr || []) {
      const px = Number(row[0]);
      const sz = Number(row[1]) * ctMult;
      if (!(px > 0)) continue;
      const key = `${venue}:${s.sym}:${sideKey}:${bkt(px)}`;
      if (sz <= 0) liveBookDepth.delete(key);
      else liveBookDepth.set(key, (isSnapshot ? (liveBookDepth.get(key) || 0) : 0) + px * sz);
    }
  }
}

export function ingestRealtimeIcebergTrade(
  venue: string,
  sym: string,
  passiveSide: "buy" | "sell",
  px: number,
  qty: number,
  tMs: number,
) {
  const s = useTerminalStore.getState();
  if (sym !== s.sym || !(px > 0) || !(qty > 0)) return;
  const usd = px * qty;

  const step = niceIcebergStep(px);
  const bpx = binPriceHalfUp(px, step, 8);
  const bkey = `${venue}:${sym}:${passiveSide}:${bpx}`;
  const list = liveTapeBuckets.get(bkey) || [];
  list.push({ t: tMs, px, qty, usd });
  const recent = list.filter((x) => x.t >= tMs - 30000);
  liveTapeBuckets.set(bkey, recent);
  if (liveTapeBuckets.size > 400) {
    const firstKey = liveTapeBuckets.keys().next().value;
    if (firstKey) liveTapeBuckets.delete(firstKey);
  }
  if (recent.length < 5) return;

  let totUsd = 0, totQty = 0, maxClip = 0, wPx = 0;
  for (const x of recent) {
    totUsd += x.usd;
    totQty += x.qty;
    wPx += x.px * x.qty;
    if (x.usd > maxClip) maxClip = x.usd;
  }
  if (totUsd < 5000 || maxClip / totUsd > 0.45) return;
  const mean = totUsd / recent.length;
  let sq = 0;
  for (const x of recent) sq += (x.usd - mean) * (x.usd - mean);
  const cv = mean > 0 ? Math.sqrt(sq / recent.length) / mean : 1;
  const depthUsd = liveBookDepth.get(bkey) || 0;
  const hiddenMult = depthUsd > 0 ? Number((totUsd / depthUsd).toFixed(2)) : 0;
  if (!(hiddenMult >= 1.25 || cv <= 0.65 || recent.length >= 8)) return;

  const firstTs = recent[0].t;
  const lastTs = recent[recent.length - 1].t;
  const kind = hiddenMult >= 1.25 || (recent.length >= 12 && cv <= 0.55) ? "RELOAD" : cv <= 0.55 ? "SPLIT" : "ABSORB";
  const score = Math.min(99, Math.max(30, Math.round(
    Math.min(35, recent.length * 2.2) +
    Math.min(30, Math.log10(Math.max(totUsd, 1000)) * 6) +
    Math.max(0, (1 - Math.min(cv, 1)) * 20) +
    (hiddenMult > 0 ? Math.min(15, hiddenMult * 5) : 5),
  )));

  s.addIcebergEvents([{
    id: `${venue}:${sym}:${passiveSide}:${Number(bpx.toFixed(6))}:ws`,
    sym,
    venue,
    side: passiveSide,
    price: Number((wPx / Math.max(totQty, 1e-9)).toFixed(6)),
    bucketPrice: bpx,
    totalUsd: Number(totUsd.toFixed(2)),
    totalQty: Number(totQty.toFixed(6)),
    fills: recent.length,
    avgClipUsd: Number(mean.toFixed(2)),
    maxClipUsd: Number(maxClip.toFixed(2)),
    cv: Number(cv.toFixed(2)),
    depthUsd: Number(depthUsd.toFixed(2)),
    hiddenMult,
    kind,
    score,
    status: "ACTIVE",
    firstTs,
    lastTs,
    durationSec: Number(((lastTs - firstTs) / 1000).toFixed(1)),
  }], s.iceSeeded);
  _chartHooks?.onRedrawOverlay();
}

let fstreamBlocked = false;
let bybitWsBlocked = false;

function visionWsSymbol(bsymLower: string): string {
  if (bsymLower === "xauusdt") return "paxgusdt";
  if (bsymLower.startsWith("1000") && bsymLower.length > 8) return bsymLower.slice(4);
  return bsymLower;
}

export function connectMultiLiqWs() {
  const s = useTerminalStore.getState();
  if (bybitWs) { try { bybitWs.close(); } catch {} bybitWs = null; }
  if (bybitPingTimer) { clearInterval(bybitPingTimer); bybitPingTimer = 0; }
  const activePair = `${s.sym.replace(/USDT$/, "")}USDT`;
  const activeOkxInst = `${s.sym.replace(/USDT$/, "")}-USDT-SWAP`;
  const assetMeta = ASSET_META[s.sym];
  const isCryptoOrSpotVenue = !assetMeta || assetMeta.assetClass === "crypto" || s.sym === "XAU";
  const bSyms = Array.from(new Set([
    ...(isCryptoOrSpotVenue ? [activePair] : []),
    "BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT", "INJUSDT", "SUIUSDT", "XAUUSDT",
  ]));
  if (!bybitWsBlocked) {
    try {
      let opened = false;
      const bws = new WebSocket("wss://stream.bybit.com/v5/public/linear");
      bybitWs = bws;
      bws.onopen = () => {
        opened = true;
        if (bybitWs !== bws) return;
        const bArgs = [
          ...bSyms.map((x) => `allLiquidation.${x}`),
          ...(isCryptoOrSpotVenue ? [`publicTrade.${activePair}`, `orderbook.50.${activePair}`] : []),
        ];
        bws.send(JSON.stringify({ op: "subscribe", args: bArgs }));
        bybitPingTimer = window.setInterval(() => {
          if (bws.readyState === WebSocket.OPEN) { try { bws.send(JSON.stringify({ op: "ping" })); } catch {} }
        }, 20000);
      };
      bws.onerror = () => {
        if (!opened) bybitWsBlocked = true;
      };
    bws.onmessage = (evt: MessageEvent) => {
      if (bybitWs !== bws) return;
      try {
        const msg = JSON.parse(String(evt.data));
        const topic = String(msg.topic || "");
        if (topic.startsWith("orderbook.50.") && msg.data) {
          updateRealtimeDepth("bybit", msg.data.b || [], msg.data.a || [], 1.0, msg.type === "snapshot");
          return;
        }
        if (topic.startsWith("publicTrade.") && Array.isArray(msg.data)) {
          for (const d of msg.data) {
            const px = Number(d.p) || 0;
            const qty = Number(d.v) || 0;
            const rawSym = String(d.s || activePair).toUpperCase().replace("USDT", "");
            const pSide: "buy" | "sell" = String(d.S || "").toLowerCase() === "sell" ? "buy" : "sell";
            ingestRealtimeIcebergTrade("bybit", rawSym, pSide, px, qty, Number(d.T || Date.now()));
          }
          return;
        }
        if (topic.startsWith("allLiquidation") && Array.isArray(msg.data)) {
          for (const d of msg.data) {
            const qty = Number(d.v) || 0;
            const px = Number(d.p) || 0;
            if (qty <= 0 || px <= 0) continue;
            const rawSym = String(d.s || "").toUpperCase().replace("USDT", "");
            const side: "long" | "short" = d.S === "Buy" ? "long" : "short";
            pushRealtimeForcePrint({ t: Number(d.T || Date.now()), sym: rawSym, venue: "bybit", side, price: px, qty, usd: qty * px });
          }
        }
      } catch {}
    };
    } catch {}
  }

  if (okxWs) { try { okxWs.close(); } catch {} okxWs = null; }
  try {
    const ows = new WebSocket("wss://ws.okx.com:8443/ws/v5/public");
    okxWs = ows;
    ows.onopen = () => {
      if (okxWs !== ows) return;
      ows.send(JSON.stringify({
        op: "subscribe",
        args: [
          { channel: "liquidation-orders", instType: "SWAP" },
          ...(isCryptoOrSpotVenue ? [{ channel: "trades", instId: activeOkxInst }, { channel: "books5", instId: activeOkxInst }] : []),
        ],
      }));
    };
    ows.onmessage = (evt: MessageEvent) => {
      if (okxWs !== ows) return;
      try {
        const msg = JSON.parse(String(evt.data));
        if (!Array.isArray(msg.data)) return;
        const ch = String(msg.arg?.channel || "");
        const curSym = useTerminalStore.getState().sym;
        if (ch === "books5") {
          const bk = msg.data[0];
          const ct = OKX_CTVAL_FALLBACK[curSym] ?? 1.0;
          if (bk) updateRealtimeDepth("okx", bk.bids || [], bk.asks || [], ct, true);
          return;
        }
        if (ch === "trades") {
          for (const d of msg.data) {
            const rawSym = String(d.instId || "").split("-")[0].toUpperCase();
            const ct = OKX_CTVAL_FALLBACK[rawSym] ?? 1.0;
            const px = Number(d.px) || 0;
            const sz = Number(d.sz) || 0;
            const pSide: "buy" | "sell" = String(d.side || "").toLowerCase() === "sell" ? "buy" : "sell";
            ingestRealtimeIcebergTrade("okx", rawSym, pSide, px, sz * ct, Number(d.ts || Date.now()));
          }
          return;
        }
        for (const block of msg.data) {
          const instId = String(block.instId || "");
          if (!instId.includes("-USDT")) continue;
          const rawSym = instId.split("-")[0].toUpperCase();
          const ct = OKX_CTVAL_FALLBACK[rawSym] ?? 1.0;
          for (const d of block.details || []) {
            const px = Number(d.bkPx) || 0;
            const sz = Number(d.sz) || 0;
            if (px <= 0 || sz <= 0) continue;
            const qty = sz * ct;
            const side: "long" | "short" = d.posSide === "short" || (!d.posSide && d.side === "buy") ? "short" : "long";
            pushRealtimeForcePrint({ t: Number(d.ts || Date.now()), sym: rawSym, venue: "okx", side, price: px, qty, usd: qty * px });
          }
        }
      } catch {}
    };
  } catch {}
}

export function connectWs() {
  const s = useTerminalStore.getState();
  const bsym = (s.sym + (s.sym.endsWith("USDT") ? "" : "USDT")).toLowerCase();
  const nextKey = `${bsym}:${s.tf}`;
  if (ws && wsBoundKey === nextKey && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) {
    return;
  }
  const keyChanged = wsBoundKey !== nextKey;
  if (ws) { ws._intentional = true; try { ws.close(); } catch {} ws = null; }
  if (wsWatchdogTimer) { clearInterval(wsWatchdogTimer); wsWatchdogTimer = 0; }
  wsBoundKey = nextKey;
  if (keyChanged) {
    formingBar = null;
    resetFormingLadderForBar(0, false);
    pendingWsAggTrades = [];
  }
  useTerminalStore.setState({ wsStatus: "CONNECTING" });

  const vsym = visionWsSymbol(bsym);
  const wsUrl = fstreamBlocked
    ? `wss://data-stream.binance.vision/stream?streams=${vsym}@bookTicker/${vsym}@aggTrade/${vsym}@kline_${s.tf}/${vsym}@depth20@100ms`
    : `wss://fstream.binance.com/stream?streams=${bsym}@bookTicker/${bsym}@aggTrade/${bsym}@kline_${s.tf}/${bsym}@markPrice@1s/${bsym}@forceOrder/!forceOrder@arr/${bsym}@depth20@100ms`;
  try {
    let openedOnce = false;
    const sock: any = new WebSocket(wsUrl);
    ws = sock;
    sock.onopen = () => {
      openedOnce = true;
      if (ws !== sock) return;
      lastWsMsgMs = Date.now();
      useTerminalStore.setState({ wsStatus: "WS LIVE" });
      wsWatchdogTimer = window.setInterval(() => {
        if (ws !== sock) { clearInterval(wsWatchdogTimer); wsWatchdogTimer = 0; return; }
        if (sock.readyState === WebSocket.OPEN && Date.now() - lastWsMsgMs > 12000) {
          useTerminalStore.setState({ wsStatus: "STALE" });
          wsBoundKey = "";
          connectWs();
        }
      }, 4000);
    };
    sock.onmessage = (evt: MessageEvent) => {
      if (ws !== sock) return;
      lastWsMsgMs = Date.now();
      const pkt = JSON.parse(evt.data);
      const stream: string = pkt.stream || "";
      const msg = pkt.data || pkt;
      const cur = useTerminalStore.getState();

      if (stream.includes("@bookTicker")) {
        const bid = parseFloat(msg.b || "0");
        const ask = parseFloat(msg.a || "0");
        if (bid > 0 && ask > 0 && Date.now() - lastAggTradeMs > 350) {
          applyRealtimePriceTick((bid + ask) * 0.5, false);
        }
        return;
      }
      if (stream.includes("@markPrice")) {
        useTerminalStore.setState({
          lastFundingRatePct: parseFloat(msg.r || "0") * 100,
          nextFundingMs: msg.T || cur.nextFundingMs,
        });
        return;
      }
      if ((stream.includes("forceOrder") || msg.e === "forceOrder") && msg.o) {
        const o = msg.o;
        const px = parseFloat(o.ap || o.p || "0");
        const qty = parseFloat(o.q || "0");
        const rawSym = String(o.s || bsym).toUpperCase().replace(/(USDT|USDC|USD)$/, "").replace(/^XAUT$/, "XAU");
        const side: "long" | "short" = o.S === "BUY" ? "short" : "long";
        pushRealtimeForcePrint({ t: Number(msg.E || o.T || Date.now()), sym: rawSym, venue: "binance", side, price: px, qty, usd: px * qty });
        return;
      }
      if (stream.includes("@depth20")) {
        updateRealtimeDepth("binance", msg.b || msg.bids || [], msg.a || msg.asks || [], 1.0, true);
        return;
      }
      if (stream.includes("@aggTrade")) {
        const px = parseFloat(msg.p || "0");
        const qty = parseFloat(msg.q || "0");
        const aggId = Number(msg.a || 0);
        const isBuyerMaker = Boolean(msg.m);
        const tMs = Number(msg.T || msg.E || Date.now());
        if (px > 0 && qty > 0) {
          lastAggTradeMs = Date.now();
          const tfSec = tfToSeconds(cur.tf);
          const tradeBucket = Math.floor(tMs / 1000 / tfSec) * tfSec;
          applyRealtimePriceTick(px, true, tradeBucket);
          ingestRealtimeIcebergTrade("binance", cur.sym, isBuyerMaker ? "buy" : "sell", px, qty, tMs);

          pendingWsAggTrades.push({ a: aggId, T: tMs, p: px, q: qty, m: isBuyerMaker });
          if (pendingWsAggTrades.length > 5000) {
            pendingWsAggTrades.splice(0, pendingWsAggTrades.length - 3500);
          }

          if (liveBarTs !== tradeBucket) {
            resetFormingLadderForBar(tradeBucket, true);
          }
          // Skip if already included in the authoritative REST seed for this forming bar
          if (
            liveLadderStats.seededBarTs === tradeBucket &&
            ((liveLadderStats.lastAggId > 0 && aggId > 0 && aggId <= liveLadderStats.lastAggId) ||
              (liveLadderStats.lastAggId === 0 && liveLadderStats.lastTradeTsMs > 0 && tMs <= liveLadderStats.lastTradeTsMs))
          ) {
            return;
          }
          if (aggId > liveLadderStats.lastAggId) liveLadderStats.lastAggId = aggId;
          if (tMs > liveLadderStats.lastTradeTsMs) liveLadderStats.lastTradeTsMs = tMs;

          const tick = cur.fpData?.fpTick || cur.liveFpTick || 0.05;
          if (tick > 0) {
            applyPrintToLiveLadder(px, qty, isBuyerMaker, tick);
            if (!wsTickTimer) {
              wsTickTimer = window.setTimeout(() => {
                wsTickTimer = 0;
                const stNow = useTerminalStore.getState();
                if (stNow.replayBarIdx < 0 && stNow.selectedSigIdx < 0) renderLiveLadderToStore();
                if (stNow.chartType !== "candles") scheduleOverlayRedraw();
              }, 120);
            }
          }
        }
        return;
      }
      const k = msg.k;
      if (!k) return;
      const barSec = Math.floor(k.t / 1000);
      if (liveBarTs && barSec !== liveBarTs) resetFormingLadderForBar(barSec, true);
      liveBarTs = barSec;
      formingBar = {
        time: barSec,
        open: parseFloat(k.o),
        high: Math.max(parseFloat(k.h), formingBar?.time === barSec ? formingBar.high : 0),
        low: Math.min(parseFloat(k.l), formingBar?.time === barSec ? formingBar.low : Infinity),
        close: parseFloat(k.c),
      };
      flushLiveCandleRaf();
      scheduleOverlayRedraw();
      if (k.x) {
        window.setTimeout(() => { void loadFootprintBars(); void loadSignals(); }, 900);
      }
    };
    sock.onclose = () => {
      if (sock._intentional || ws !== sock) return;
      if (!openedOnce && !fstreamBlocked) {
        fstreamBlocked = true;
        wsBoundKey = "";
        setTimeout(() => { if (ws === sock) connectWs(); }, 120);
        return;
      }
      useTerminalStore.setState({ wsStatus: "RECONNECTING" });
      wsBoundKey = "";
      setTimeout(() => { if (ws === sock) connectWs(); }, 3000);
    };
    sock.onerror = () => {
      if (ws === sock) useTerminalStore.setState({ wsStatus: "REST ONLY" });
    };
  } catch {
    useTerminalStore.setState({ wsStatus: "REST ONLY" });
  }
}

export async function loadChart(forceFit = false, silent = false) {
  const s = useTerminalStore.getState();
  const reqSym = s.sym;
  const reqTf = s.tf;
  const mySeq = ++chartSeq;
  if (chartAbort) chartAbort.abort();
  chartAbort = new AbortController();
  if (!silent) useTerminalStore.setState({ syncing: true });
  try {
    const resp = await fetch(`/api/liq/chart?sym=${encodeURIComponent(reqSym)}&tf=${reqTf}&window=${s.win}&model=${s.model}&mode=${s.mode}`, { signal: chartAbort.signal });
    const d = await resp.json();
    const cur = useTerminalStore.getState();
    if (mySeq !== chartSeq || !d.ok || cur.sym !== reqSym || cur.tf !== reqTf) return;
    const lastC = d.candles?.[d.candles.length - 1];
    const keepLiveBar = Boolean(lastC && formingBar && formingBar.time === Number(lastC.time) && Date.now() - lastWsMsgMs < 2000);
    if (lastC) {
      if (keepLiveBar && formingBar) {
        formingBar.high = Math.max(formingBar.high, Number(lastC.high));
        formingBar.low = Math.min(formingBar.low, Number(lastC.low));
        lastC.high = formingBar.high;
        lastC.low = formingBar.low;
        lastC.close = formingBar.close;
      } else {
        formingBar = {
          time: Number(lastC.time),
          open: Number(lastC.open),
          high: Number(lastC.high),
          low: Number(lastC.low),
          close: Number(lastC.close),
        };
      }
      if (!liveBarTs) liveBarTs = formingBar.time;
    }
    const nextLivePx = keepLiveBar && formingBar ? formingBar.close : d.lastPrice;
    useTerminalStore.setState({
      data: d,
      livePrice: nextLivePx,
      lastCandleOpen: lastC ? Number(lastC.open) : null,
      liveStats: d.liveStats || s.liveStats,
    });
    _chartHooks?.onChartPayload(d, forceFit);
    if (lastC) useTerminalStore.getState().evaluateLevelHits(lastC.high, lastC.low, lastC.close, lastC.time);
  } catch (e: any) {
    if (e?.name !== "AbortError") {
      useTerminalStore.setState({ customHudText: `Load error: ${String(e?.message || e)}` });
    }
  } finally {
    useTerminalStore.setState({ syncing: false });
  }
}

export async function loadFootprintBars(startTs?: number, endTs?: number) {
  const s = useTerminalStore.getState();
  const reqSym = s.sym;
  const reqTf = s.tf;
  const reqMult = s.fpTickMult || 0;
  const reqImb = s.fpImbRatio || 3.0;
  if (fpAbort) fpAbort.abort();
  fpAbort = new AbortController();
  let q =
    `/api/liq/fp?sym=${encodeURIComponent(reqSym)}&tf=${reqTf}&window=${s.win}&model=${s.model}&mode=${s.mode}` +
    `&tick_mult=${reqMult}&imb_ratio=${reqImb}`;
  if (startTs !== undefined && endTs !== undefined) q += `&start=${startTs}&end=${endTs}`;
  try {
    const resp = await fetch(q, { signal: fpAbort.signal });
    const j = await resp.json();
    const cur = useTerminalStore.getState();
    if (!j?.ok || cur.sym !== reqSym || cur.tf !== reqTf || (cur.fpTickMult || 0) !== reqMult) return;
    const mergedBars = !cur.fpData || startTs === undefined || cur.fpData.fpTick !== j.fpTick
      ? (j.bars || {})
      : { ...cur.fpData.bars, ...(j.bars || {}) };
    const nextFp = {
      fpTick: j.fpTick,
      baseFpTick: j.baseFpTick,
      tickMult: j.tickMult,
      fpSource: j.fpSource,
      coveredBars: Object.keys(mergedBars).length,
      formingBarTs: j.formingBarTs,
      lastAggId: j.lastAggId,
      lastTradeTsMs: j.lastTradeTsMs,
      formingIsExactAgg: j.formingIsExactAgg,
      bars: mergedBars,
    };
    useTerminalStore.setState({ fpData: nextFp, liveFpTick: j.fpTick > 0 ? j.fpTick : cur.liveFpTick });
    if (startTs === undefined) {
      seedFormingLadderFromRest(j, reqTf);
    }
    _chartHooks?.onRedrawOverlay();
  } catch {}
}

export function maybeFetchVisibleFootprint(r: any) {
  const s = useTerminalStore.getState();
  const d = s.data;
  if (!d?.candles?.length || !r) return;
  const i0 = Math.max(0, Math.floor(r.from));
  const i1 = Math.min(d.candles.length - 1, Math.ceil(r.to));
  if (i1 <= i0 || i1 - i0 > 220) return;
  const sTs = d.candles[i0].time;
  const eTs = d.candles[i1].time;
  const spanKey = `${s.sym}|${s.tf}|${s.fpTickMult || 0}|${sTs}|${eTs}`;
  if (spanKey === lastFpSpanKey) return;
  let missing = 0;
  for (let i = i0; i <= i1; i++) {
    if (!s.fpData?.bars?.[String(d.candles[i].time)]) missing++;
  }
  if (missing > 6) {
    lastFpSpanKey = spanKey;
    loadFootprintBars(sTs, eTs);
  }
}

export async function loadSignals() {
  const s = useTerminalStore.getState();
  if (sigAbort) sigAbort.abort();
  sigAbort = new AbortController();
  try {
    const resp = await fetch(`/api/liq/signals?sym=${encodeURIComponent(s.sym)}&tf=${s.tf}&window=${s.win}&model=${s.model}&mode=${s.mode}`, { signal: sigAbort.signal });
    const sd = await resp.json();
    if (sd.ok) {
      useTerminalStore.setState((cur) => ({
        sigData: sd,
        liveFpTick: sd.fpTick > 0 ? sd.fpTick : cur.liveFpTick,
      }));
      if (liveLadderMap.size === 0 && sd.recentLadders) {
        const keys = Object.keys(sd.recentLadders).sort();
        const lastKey = keys[keys.length - 1];
        if (lastKey) {
          useTerminalStore.getState().showLadderPreview(
            sd.recentLadders[lastKey],
            `${s.sym} Latest Closed (step ${sd.fpTick})`,
            "CLOSED",
            null,
          );
        }
      }
      _chartHooks?.onEngineOrPinChanged();
    }
  } catch {}
}

export async function loadConfluence() {
  const s = useTerminalStore.getState();
  if (confAbort) confAbort.abort();
  confAbort = new AbortController();
  try {
    const resp = await fetch(`/api/liq/confluence?sym=${encodeURIComponent(s.sym)}&model=${s.model}&mode=${s.mode}`, { signal: confAbort.signal });
    const conf = await resp.json();
    useTerminalStore.setState({ conf });
    const lc = useTerminalStore.getState().data?.candles?.slice(-1)?.[0];
    if (lc) useTerminalStore.getState().evaluateLevelHits(lc.high, lc.low, lc.close, lc.time);
    _chartHooks?.onEngineOrPinChanged();
  } catch {}
}

export async function loadLiveEngine() {
  try {
    const resp = await fetch(`/api/liq/live-engine`);
    const liveEngine = await resp.json();
    useTerminalStore.setState({ liveEngine });
    _chartHooks?.onEngineOrPinChanged();
  } catch {}
}

export async function refreshLiveStats() {
  const s = useTerminalStore.getState();
  try {
    const resp = await fetch(`/api/liq/live?sym=${encodeURIComponent(s.sym)}`);
    const j = await resp.json();
    if (j.ok) {
      useTerminalStore.setState((cur) => ({
        liveStats: j,
        lastFundingRatePct: j.fundingRatePct ?? cur.lastFundingRatePct,
        nextFundingMs: j.nextFundingTimeMs ?? cur.nextFundingMs,
      }));
      const apiPx = Number(j.lastPrice || j.markPrice || 0);
      if (apiPx > 0 && Date.now() - lastWsMsgMs > 900) {
        applyRealtimePriceTick(apiPx, true);
      }
    }
  } catch {}
}

export async function loadLiqTape() {
  const s = useTerminalStore.getState();
  const prevTopTs = s.liqTapeRows[0]?.t || 0;
  try {
    const qSym = s.liqTapeScope === "sym" ? s.sym : "ALL";
    const urls = [`/api/liq/tape?sym=${encodeURIComponent(qSym)}&limit=120`];
    if (qSym === "ALL" && s.sym) urls.push(`/api/liq/tape?sym=${encodeURIComponent(s.sym)}&limit=40`);
    const resps = await Promise.all(urls.map((u) => fetch(u).then((r) => r.json()).catch(() => null)));
    const combined: LiqTapeEvent[] = [];
    for (const j of resps) if (j?.ok && Array.isArray(j.events)) combined.push(...j.events);
    if (combined.length) {
      let newestTxt: string | null = null;
      if (s.liqTapeSeeded) {
        const freshest = combined
          .filter((ev) => ev.t > prevTopTs && (s.liqTapeScope === "all" || ev.sym === s.sym))
          .sort((a, b) => b.t - a.t || b.usd - a.usd)[0];
        if (freshest) {
          const sideLbl = freshest.side === "short" ? "SHORT LIQ" : "LONG LIQ";
          const tStr = new Date(freshest.t).toISOString().slice(11, 19);
          newestTxt = `${freshest.sym} ${sideLbl} ${fmtUsd(freshest.usd)} @ ${fmtPx(freshest.price)} [${freshest.venue.toUpperCase()}] (${tStr})`;
        }
      }
      useTerminalStore.getState().addLiqTapeEvents(combined, false, newestTxt);
    }
    useTerminalStore.setState({ liqTapeSeeded: true });
  } catch {}
}

export async function loadIcebergs() {
  const s = useTerminalStore.getState();
  if (iceAbort) iceAbort.abort();
  iceAbort = new AbortController();
  const reqSym = s.sym;
  try {
    const resp = await fetch(`/api/liq/icebergs?sym=${encodeURIComponent(reqSym)}&limit=100&min_usd=5000`, { signal: iceAbort.signal });
    const j = await resp.json();
    if (j?.ok && reqSym === useTerminalStore.getState().sym && Array.isArray(j.events)) {
      useTerminalStore.getState().addIcebergEvents(j.events, useTerminalStore.getState().iceSeeded);
      useTerminalStore.setState({ iceSeeded: true });
      _chartHooks?.onRedrawOverlay();
    }
  } catch {}
}

export async function loadDomSnapshot() {
  const s = useTerminalStore.getState();
  if (domAbort) domAbort.abort();
  domAbort = new AbortController();
  const reqSym = s.sym;
  try {
    const resp = await fetch(`/api/liq/dom?sym=${encodeURIComponent(reqSym)}&levels=20`, { signal: domAbort.signal });
    const j = await resp.json();
    if (j?.ok && reqSym === useTerminalStore.getState().sym) {
      useTerminalStore.setState({ domSnapshot: j });
    }
  } catch {}
}

export async function loadWhales() {
  const s = useTerminalStore.getState();
  if (whalesAbort) whalesAbort.abort();
  whalesAbort = new AbortController();
  const reqSym = s.sym;
  const scope = s.whalesScope || "sym";
  const minUsd = Math.max(1000, Number(s.whalesMinUsd || 25000));
  const namedOnly = s.whalesFilter === "named" ? "1" : "0";
  const smartOnly = s.whalesFilter === "smart" ? "1" : "0";
  const custom = s.customWhaleRaw || "";
  useTerminalStore.setState({ whalesLoading: true });
  try {
    const url =
      `/api/liq/whales?sym=${encodeURIComponent(reqSym)}` +
      `&scope=${encodeURIComponent(scope)}` +
      `&min_usd=${minUsd}` +
      `&limit=120` +
      `&named_only=${namedOnly}` +
      `&smart_only=${smartOnly}` +
      `&custom=${encodeURIComponent(custom)}`;
    const resp = await fetch(url, { signal: whalesAbort.signal });
    const j = await resp.json();
    if (j?.ok && reqSym === useTerminalStore.getState().sym) {
      useTerminalStore.setState({ whalesData: j, whalesLoading: false });
      _chartHooks?.onRedrawOverlay();
    } else {
      useTerminalStore.setState({ whalesLoading: false });
    }
  } catch (err: any) {
    if (err?.name !== "AbortError") {
      useTerminalStore.setState({ whalesLoading: false });
    }
  }
}

let gexAbort: AbortController | null = null;
export async function loadGexLevels() {
  const s = useTerminalStore.getState();
  if (gexAbort) gexAbort.abort();
  gexAbort = new AbortController();
  const reqSym = s.sym;
  try {
    const resp = await fetch(`/api/liq/gex?sym=${encodeURIComponent(reqSym)}`, { signal: gexAbort.signal });
    const j = await resp.json();
    if (j?.ok && reqSym === useTerminalStore.getState().sym) {
      useTerminalStore.setState({ gexData: j });
      _chartHooks?.onEngineOrPinChanged();
    }
  } catch {}
}

let sweepTimingAbort: AbortController | null = null;
let sweepRadarAbort: AbortController | null = null;
const _alertedSweepStages = new Map<string, number>();

export function evaluateSweepZoneAlerts(nowMs: number = Date.now()) {
  const s = useTerminalStore.getState();
  if (!s.sweepAlertsOn) return;
  const leadSec = Number(s.sweepAlertLeadMin || 30) * 60;

  const checkCandidate = (sym: string, z: SweepZonePrediction, compMs: number, baseSpot: number, liveSpot: number | null) => {
    const remSec = computeLiveZoneCountdownSec(z, compMs, baseSpot, liveSpot, s.sweepTimerMode, nowMs);
    const bucketKey = `${sym}:${z.side}:${Math.round(z.wall_price * 100) / 100}`;

    if (remSec === 0) {
      const kNow = `${bucketKey}:NOW`;
      const prev = _alertedSweepStages.get(kNow) || 0;
      if (nowMs - prev > 15 * 60 * 1000) {
        _alertedSweepStages.set(kNow, nowMs);
        playSweepRadarChime("sweeping_now", z.side, s.soundAlertsOn, false);
        const title = `⚡ ${sym} SWEEPING ${z.side.toUpperCase()} ZONE NOW`;
        const sub = `$${fmtPx(z.zone_low)}–$${fmtPx(z.zone_high)} (${fmtUsd(z.zone_usd)}) · Check 1m Footprint!`;
        notifyBrowserSweep(title, sub);
        useTerminalStore.setState((cur) => ({
          hitToasts: [{ id: `${kNow}:${nowMs}`, title, subtitle: sub, side: z.side }, ...cur.hitToasts].slice(0, 4),
        }));
      }
      return;
    }

    if (remSec <= leadSec && z.sweep_prob["4h"] >= 0.28) {
      const kPre = `${bucketKey}:PRE`;
      const prev = _alertedSweepStages.get(kPre) || 0;
      if (nowMs - prev > 20 * 60 * 1000) {
        _alertedSweepStages.set(kPre, nowMs);
        playSweepRadarChime("warning", z.side, s.soundAlertsOn, false);
        const title = `⏱ ${sym} ${z.side.toUpperCase()} SWEEP IN ~${fmtReverseTimer(remSec)}`;
        const sub = `Zone $${fmtPx(z.zone_low)}–$${fmtPx(z.zone_high)} (${fmtUsd(z.zone_usd)}) · P(4h)=${Math.round(z.sweep_prob["4h"] * 100)}%`;
        notifyBrowserSweep(title, sub);
        useTerminalStore.setState((cur) => ({
          hitToasts: [{ id: `${kPre}:${nowMs}`, title, subtitle: sub, side: z.side }, ...cur.hitToasts].slice(0, 4),
        }));
      }
    }
  };

  if (s.sweepTiming?.ok) {
    const st = s.sweepTiming;
    for (const z of [...st.short_walls_above.slice(0, 1), ...st.long_walls_below.slice(0, 1)]) {
      checkCandidate(s.sym, z, st.computed_at_ms, st.spot_price, s.livePrice);
    }
  }
  if (s.sweepRadar?.items?.length) {
    for (const item of s.sweepRadar.items) {
      if (item.sym === s.sym) continue;
      checkCandidate(item.sym, item.hottest_zone, item.computed_at_ms, item.spot_price, null);
    }
  }
}

export async function loadSweepTiming() {
  const s = useTerminalStore.getState();
  if (sweepTimingAbort) sweepTimingAbort.abort();
  sweepTimingAbort = new AbortController();
  const reqSym = s.sym;
  try {
    const url =
      `/api/liq/sweep-timing?sym=${encodeURIComponent(reqSym)}` +
      `&tf=${encodeURIComponent(s.tf)}&window=${encodeURIComponent(s.win)}` +
      `&model=${s.model}&mode=${encodeURIComponent(s.mode)}`;
    const resp = await fetch(url, { signal: sweepTimingAbort.signal });
    const j = await resp.json();
    if (j?.ok && reqSym === useTerminalStore.getState().sym) {
      useTerminalStore.setState({ sweepTiming: j });
      evaluateSweepZoneAlerts();
      _chartHooks?.onRedrawOverlay();
    }
  } catch {}
}

export async function loadSweepRadar() {
  const s = useTerminalStore.getState();
  if (sweepRadarAbort) sweepRadarAbort.abort();
  sweepRadarAbort = new AbortController();
  useTerminalStore.setState({ sweepRadarLoading: true });
  try {
    const packId = s.sweepRadarPack || "core";
    const packEntry = RADAR_PACK_OPTIONS.find((p) => p.id === packId) || RADAR_PACK_OPTIONS[0];
    const symsSet = new Set([...(packEntry?.syms || []), s.sym]);
    const symsParam = Array.from(symsSet).slice(0, 20).join(",");
    const url = `/api/liq/sweep-radar?pack=${encodeURIComponent(packId)}&syms=${encodeURIComponent(symsParam)}&model=${s.model}&mode=${encodeURIComponent(s.mode)}`;
    const resp = await fetch(url, { signal: sweepRadarAbort.signal });
    const j = await resp.json();
    if (j?.ok) {
      useTerminalStore.setState({ sweepRadar: j, sweepRadarLoading: false });
      evaluateSweepZoneAlerts();
    } else {
      useTerminalStore.setState({ sweepRadarLoading: false });
    }
  } catch (err: any) {
    if (err?.name !== "AbortError") {
      useTerminalStore.setState({ sweepRadarLoading: false });
    }
  }
}

export async function loadAll(fit = false) {
  const s = useTerminalStore.getState();
  if (!s.data) clearRealtimeBuffers();
  lastFpSpanKey = "";
  connectWs();
  connectMultiLiqWs();
  const tasks: Promise<any>[] = [
    loadChart(fit).then(() => loadSweepTiming()),
    loadSignals(),
    loadConfluence(),
    loadLiveEngine(),
    loadLiqTape(),
    loadIcebergs(),
    loadDomSnapshot(),
    loadWhales(),
    loadGexLevels(),
    loadFootprintBars(),
  ];
  if (!s.sweepRadar && !s.sweepRadarLoading) {
    tasks.push(loadSweepRadar());
  }
  await Promise.all(tasks);
}

export async function toggleExecutionSwitch() {
  const cur = useTerminalStore.getState();
  const next = !Boolean(cur.liveEngine?.execution_enabled);
  const csrfTok = document.querySelector('meta[name="terminal-csrf"]')?.getAttribute("content") || "";
  try {
    const resp = await fetch("/api/liq/live-engine/toggle", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Terminal-Token": csrfTok },
      body: JSON.stringify({ enabled: next, actor: "ui" }),
    });
    const j = await resp.json();
    if (j.ok) {
      useTerminalStore.setState({ liveEngine: j });
      _chartHooks?.onEngineOrPinChanged();
    }
  } catch {}
}
