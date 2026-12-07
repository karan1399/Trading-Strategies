import { fetchTerminal, sameChartQuery } from "./terminalApi";
import { hydrateBridgeBosSyms, hydrateBridgeForSelection, hydrateBridgeRadarPack, stopClientBridgeLoops, waitCompanionBridgeIfActive, waitInitialBridgeIfActive } from "./clientLiveBridge";
import { RealtimeBook, isNewAggregateTrade, scaleDepthLevels, spotFallbackPriceScale, visionWsSymbol } from "../utils/realtimeBook";
import { useTerminalStore } from "../store/terminalStore";
import { ASSET_META, FpBarEntry, FpSignal, isFxSym, LiqTapeEvent, RADAR_PACK_OPTIONS, SweepZonePrediction } from "../types/terminal";
import { binPriceHalfUp, computeLadderAnalytics, computeLiveZoneCountdownSec, fmtPx, fmtReverseTimer, fmtUsd, niceIcebergStep, tfToSeconds } from "../utils/formatters";
import { notifyBrowserSweep, playBosSignalChime, playSweepRadarChime } from "./audioAlerts";

const OKX_CTVAL_FALLBACK: Record<string, number> = {
  BTC: 0.01, ETH: 0.1, SOL: 1, XRP: 100, DOGE: 1000, ADA: 100,
  XAU: 0.001, XAG: 1, INJ: 1, SUI: 1, AVAX: 1, LINK: 1, BNB: 0.01,
  LTC: 1, DOT: 1, UNI: 1, AAVE: 0.1, BCH: 0.1, NEAR: 10, XLM: 100,
  TRX: 1000, HYPE: 1, ZEC: 0.1, TAO: 0.01, APT: 1, ARB: 10, OP: 1,
  TIA: 1, SEI: 10, HBAR: 100, WLD: 1, ENA: 10, PENDLE: 1, RENDER: 1,
  ONDO: 10, WIF: 10, TRUMP: 1, PAXG: 0.01,
  "1000PEPE": 10000, "1000SHIB": 1000, "1000BONK": 100, "1000FLOKI": 100,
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
  const defaultBucket =
    !j.formingBarTs && !j.bars?.[String(nowBucket)] && j.bars?.[String(nowBucket - tfSec)]
      ? nowBucket - tfSec
      : nowBucket;
  const targetTs = Number(j.formingBarTs || defaultBucket);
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

  if (formingBar && nowBucket < formingBar.time) return;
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
const venueBooks = new Map<string, RealtimeBook>();
const liveTapeBuckets = new Map<string, { t: number; px: number; qty: number; usd: number }[]>();

let chartAbort: AbortController | null = null;
let sigAbort: AbortController | null = null;
let fpAbort: AbortController | null = null;
let confAbort: AbortController | null = null;
let iceReq: { key: string; controller: AbortController } | null = null;
let deepReq: { key: string; controller: AbortController } | null = null;
let quantReq: { key: string; controller: AbortController } | null = null;
let domReq: { key: string; controller: AbortController } | null = null;
let whalesReq: { key: string; controller: AbortController } | null = null;
let gexReq: { key: string; controller: AbortController } | null = null;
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
  venueBooks.clear();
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
      subtitle: `${s.sym} ${s.tf.toUpperCase()} · POC ${isFxSym(s.sym) ? "" : "$"}${fmtPx(metrics.poc, s.data?.priceStep, s.data?.priceDecimals)} · step ${tick}`,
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
  const minUsd = Math.max(0, Number(s.bigLiqThreshUsd || 0));
  if (minUsd > 0 && ev.usd < minUsd) return;
  const showPrint = ev.sym === s.sym || s.liqTapeScope === "all";
  const sideLbl = ev.side === "short" ? "SHORT LIQ" : "LONG LIQ";
  const tStr = new Date(ev.t).toISOString().slice(11, 19);
  const txt = showPrint ? `${ev.sym} ${sideLbl} ${fmtUsd(ev.usd)} @ ${isFxSym(ev.sym) ? "" : "$"}${fmtPx(ev.price)} [${ev.venue.toUpperCase()}] (${tStr})` : null;
  s.addLiqTapeEvents([ev], true, txt);
}

function updateRealtimeDepth(venue: string, bids: [any, any][], asks: [any, any][], ctMult = 1.0, isSnapshot = true) {
  const s = useTerminalStore.getState();
  const refPx = Number(bids?.[0]?.[0] || asks?.[0]?.[0] || s.livePrice || 0);
  if (!(refPx > 0)) return;
  const step = niceIcebergStep(refPx);
  let book = venueBooks.get(venue);
  if (!book) { book = new RealtimeBook(); venueBooks.set(venue, book); }
  book.update(bids, asks, ctMult, isSnapshot);
  const prefix = `${venue}:${s.sym}:`;
  for (const key of liveBookDepth.keys()) {
    if (key.startsWith(prefix)) liveBookDepth.delete(key);
  }
  for (const [key, usd] of book.buckets((px) => binPriceHalfUp(px, step, 8))) {
    liveBookDepth.set(`${prefix}${key}`, usd);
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

let fstreamBlockedUntil = 0;
let bybitWsBlockedUntil = 0;
const WS_BLOCK_TTL_MS = 300_000;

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
  if (Date.now() >= bybitWsBlockedUntil) {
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
        if (!opened) bybitWsBlockedUntil = Date.now() + WS_BLOCK_TTL_MS;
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
  if (isFxSym(s.sym)) {
    if (ws) { ws._intentional = true; try { ws.close(); } catch {} ws = null; }
    if (wsWatchdogTimer) { clearInterval(wsWatchdogTimer); wsWatchdogTimer = 0; }
    const nextKey = `FX:${s.sym}:${s.tf}`;
    if (wsBoundKey !== nextKey) {
      wsBoundKey = nextKey;
      formingBar = null;
      useTerminalStore.setState({ wsStatus: "CONNECTING" });
    }
    return;
  }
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
  const usingSpotFallback = Date.now() < fstreamBlockedUntil;
  const { pxMult: spotPxMult, qtyMult: spotQtyMult } = spotFallbackPriceScale(bsym, vsym, usingSpotFallback);
  const wsUrl = usingSpotFallback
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
      useTerminalStore.setState({ wsStatus: usingSpotFallback ? "SPOT FALLBACK" : "WS LIVE" });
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
      const cur = useTerminalStore.getState();
      if (isFxSym(cur.sym)) return;
      lastWsMsgMs = Date.now();
      let pkt: any;
      try { pkt = JSON.parse(String(evt.data)); } catch { return; }
      if (!pkt || typeof pkt !== "object") return;
      const stream: string = pkt.stream || "";
      const msg = pkt.data || pkt;

      if (stream.includes("@bookTicker")) {
        const bid = parseFloat(msg.b || "0") * spotPxMult;
        const ask = parseFloat(msg.a || "0") * spotPxMult;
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
        const rawBids = msg.b || msg.bids || [];
        const rawAsks = msg.a || msg.asks || [];
        updateRealtimeDepth(
          "binance",
          scaleDepthLevels(rawBids, spotPxMult, spotQtyMult),
          scaleDepthLevels(rawAsks, spotPxMult, spotQtyMult),
          1.0,
          true,
        );
        return;
      }
      if (stream.includes("@aggTrade")) {
        const px = parseFloat(msg.p || "0") * spotPxMult;
        const qty = parseFloat(msg.q || "0") * spotQtyMult;
        const aggId = Number(msg.a || 0);
        const isBuyerMaker = Boolean(msg.m);
        const tMs = Number(msg.T || msg.E || Date.now());
        if (Number.isFinite(px) && px > 0 && Number.isFinite(qty) && qty > 0) {
          if (!isNewAggregateTrade(aggId, tMs, liveLadderStats.lastAggId, liveLadderStats.lastTradeTsMs)) return;
          lastAggTradeMs = Date.now();
          const tfSec = tfToSeconds(cur.tf);
          const tradeBucket = Math.floor(tMs / 1000 / tfSec) * tfSec;
          if (formingBar && tradeBucket < formingBar.time) return;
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
      if (![barSec, Number(k.o), Number(k.h), Number(k.l), Number(k.c)].every(Number.isFinite)) return;
      if (k.x) {
        window.setTimeout(() => {
          if (ws !== sock) return;
          void loadFootprintBars(); void loadSignals();
        }, 900);
      }
      if (formingBar && barSec < formingBar.time) return;
      if (liveBarTs && barSec !== liveBarTs) resetFormingLadderForBar(barSec, true);
      liveBarTs = barSec;
      formingBar = {
        time: barSec,
        open: parseFloat(k.o) * spotPxMult,
        high: Math.max(parseFloat(k.h) * spotPxMult, formingBar?.time === barSec ? formingBar.high : 0),
        low: Math.min(parseFloat(k.l) * spotPxMult, formingBar?.time === barSec ? formingBar.low : Infinity),
        close: parseFloat(k.c) * spotPxMult,
      };
      flushLiveCandleRaf();
      scheduleOverlayRedraw();
    };
    sock.onclose = () => {
      if (sock._intentional || ws !== sock) return;
      if (!openedOnce && !usingSpotFallback) {
        fstreamBlockedUntil = Date.now() + WS_BLOCK_TTL_MS;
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
  if (silent && chartAbort) return;
  const reqSym = s.sym;
  const reqTf = s.tf;
  const mySeq = ++chartSeq;
  if (chartAbort) chartAbort.abort();
  const controller = new AbortController();
  chartAbort = controller;
  const timeout = window.setTimeout(() => controller.abort(), 45_000);
  if (!silent) useTerminalStore.setState({ syncing: true, chartError: null });
  const isCurrent = () => {
    const cur = useTerminalStore.getState();
    return mySeq === chartSeq && cur.sym === reqSym && cur.tf === reqTf &&
      cur.win === s.win && cur.model === s.model && cur.mode === s.mode;
  };
  try {
    const resp = await fetchTerminal(`/api/liq/chart?sym=${encodeURIComponent(reqSym)}&tf=${reqTf}&window=${s.win}&model=${s.model}&mode=${s.mode}`, { signal: controller.signal }, 45_000);
    const d = await resp.json();
    if (!isCurrent()) return;
    if (!resp.ok || !d.ok || !d.candles?.length) {
      throw new Error(d.error || d.reason || (resp.ok ? "No candle data returned" : `HTTP ${resp.status}`));
    }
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
    useTerminalStore.setState((current) => ({
      data: d,
      chartError: null,
      livePrice: nextLivePx,
      lastCandleOpen: lastC ? Number(lastC.open) : null,
      liveStats: current.liveStats || d.liveStats,
    }));
    _chartHooks?.onChartPayload(d, forceFit);
    if (lastC) useTerminalStore.getState().evaluateLevelHits(lastC.high, lastC.low, lastC.close, lastC.time);
  } catch (e: any) {
    if (isCurrent()) {
      useTerminalStore.setState({ chartError: e?.name === "AbortError" ? "Chart request timed out" : String(e?.message || e) });
    }
  } finally {
    window.clearTimeout(timeout);
    if (chartAbort === controller) {
      chartAbort = null;
      useTerminalStore.setState({ syncing: false });
    }
  }
}

let fpFullInFlight = false;

export async function loadFootprintBars(startTs?: number, endTs?: number) {
  const s = useTerminalStore.getState();
  const reqSym = s.sym;
  const reqTf = s.tf;
  const reqMult = s.fpTickMult || 0;
  const reqImb = s.fpImbRatio || 3.0;
  if (fpAbort) fpAbort.abort();
  const controller = new AbortController();
  fpAbort = controller;
  fpFullInFlight = startTs === undefined;
  let q =
    `/api/liq/fp?sym=${encodeURIComponent(reqSym)}&tf=${reqTf}&window=${s.win}&model=${s.model}&mode=${s.mode}` +
    `&tick_mult=${reqMult}&imb=${reqImb}&imb_ratio=${reqImb}`;
  if (startTs !== undefined && endTs !== undefined) q += `&start=${startTs}&end=${endTs}`;
  try {
    const resp = await fetchTerminal(q, { signal: controller.signal });
    const j = await resp.json();
    const cur = useTerminalStore.getState();
    if (fpAbort !== controller || !j?.ok || cur.sym !== reqSym || cur.tf !== reqTf ||
      cur.win !== s.win || cur.model !== s.model || cur.mode !== s.mode ||
      (cur.fpTickMult || 0) !== reqMult || (cur.fpImbRatio || 3.0) !== reqImb) return;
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
  } catch {} finally {
    if (fpAbort === controller) {
      fpAbort = null;
      fpFullInFlight = false;
    }
  }
}

export function maybeFetchVisibleFootprint(r: any) {
  if (fpFullInFlight) return;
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
  const reqSym = s.sym;
  if (sigAbort) sigAbort.abort();
  const controller = new AbortController();
  sigAbort = controller;
  try {
    const resp = await fetchTerminal(`/api/liq/signals?sym=${encodeURIComponent(reqSym)}&tf=${s.tf}&window=${s.win}&model=${s.model}&mode=${s.mode}`, { signal: controller.signal });
    const sd = await resp.json();
    const cur = useTerminalStore.getState();
    if (sd.ok && !sd.stale && sigAbort === controller && sameChartQuery(cur, s)) {
      useTerminalStore.setState((c) => ({
        sigData: sd,
        liveFpTick: sd.fpTick > 0 ? sd.fpTick : c.liveFpTick,
      }));
      evaluateBosSignalAlerts();
      if (liveLadderMap.size === 0 && sd.recentLadders) {
        const keys = Object.keys(sd.recentLadders).sort();
        const lastKey = keys[keys.length - 1];
        if (lastKey) {
          const lastLad = sd.recentLadders[lastKey];
          const pocTag =
            lastLad?.pocPrice != null
              ? ` · POC ${isFxSym(reqSym) ? "" : "$"}${fmtPx(lastLad.pocPrice, cur.data?.priceStep, cur.data?.priceDecimals)}`
              : "";
          useTerminalStore.getState().showLadderPreview(
            lastLad,
            `${reqSym} Latest Closed${pocTag} (step ${sd.fpTick})`,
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
  const reqSym = s.sym;
  if (confAbort) confAbort.abort();
  const controller = new AbortController();
  confAbort = controller;
  try {
    await waitCompanionBridgeIfActive();
    if (confAbort !== controller) return;
    const resp = await fetchTerminal(`/api/liq/confluence?sym=${encodeURIComponent(reqSym)}&model=${s.model}&mode=${s.mode}`, { signal: controller.signal }, 25_000);
    const conf = await resp.json();
    const cur = useTerminalStore.getState();
    if (confAbort !== controller || !sameChartQuery(cur, s)) return;
    useTerminalStore.setState({ conf });
    const lc = cur.data?.candles?.slice(-1)?.[0];
    if (lc) useTerminalStore.getState().evaluateLevelHits(lc.high, lc.low, lc.close, lc.time);
    _chartHooks?.onEngineOrPinChanged();
  } catch {}
}

let engineRequest: Promise<void> | null = null;
let engineRevision = 0;

export function loadLiveEngine(): Promise<void> {
  if (engineRequest) return engineRequest;
  const revision = engineRevision;
  engineRequest = (async () => {
    try {
      const resp = await fetchTerminal("/api/liq/live-engine");
      const liveEngine = await resp.json();
      if (revision !== engineRevision) return;
      useTerminalStore.setState({ liveEngine, engineLastReceivedAt: Date.now(), engineError: null });
      _chartHooks?.onEngineOrPinChanged();
    } catch (error) {
      if (revision === engineRevision) {
        useTerminalStore.setState({ engineError: error instanceof Error ? error.message : "Engine unavailable" });
      }
    } finally {
      engineRequest = null;
    }
  })();
  return engineRequest;
}

let liveStatsRequest: { sym: string; controller: AbortController } | null = null;

export async function refreshLiveStats() {
  const reqSym = useTerminalStore.getState().sym;
  if (liveStatsRequest?.sym === reqSym) return;
  liveStatsRequest?.controller.abort();
  const controller = new AbortController();
  liveStatsRequest = { sym: reqSym, controller };
  const timeout = window.setTimeout(() => controller.abort(), 10_000);
  try {
    await waitInitialBridgeIfActive();
    if (liveStatsRequest?.controller !== controller) return;
    const resp = await fetchTerminal(`/api/liq/live?sym=${encodeURIComponent(reqSym)}`, { signal: controller.signal });
    const j = await resp.json();
    const cur = useTerminalStore.getState();
    if (j.ok && cur.sym === reqSym && liveStatsRequest?.controller === controller) {
      useTerminalStore.setState((c) => ({
        liveStats: j,
        lastFundingRatePct: j.fundingRatePct ?? c.lastFundingRatePct,
        nextFundingMs: j.nextFundingTimeMs ?? c.nextFundingMs,
      }));
      const apiPx = Number(j.lastPrice || j.markPrice || 0);
      if (apiPx > 0 && (isFxSym(reqSym) || Date.now() - lastWsMsgMs > 900)) {
        applyRealtimePriceTick(apiPx, true);
        if (isFxSym(reqSym)) useTerminalStore.setState({ wsStatus: "MT5+FX LIVE" });
      }
    }
  } catch {} finally {
    window.clearTimeout(timeout);
    if (liveStatsRequest?.controller === controller) liveStatsRequest = null;
  }
}

let liqTapeInFlight = false;

export async function loadLiqTape() {
  if (liqTapeInFlight) return;
  liqTapeInFlight = true;
  const s = useTerminalStore.getState();
  const prevTopTs = s.liqTapeRows[0]?.t || 0;
  const minUsd = Math.max(0, Number(s.bigLiqThreshUsd || 0));
  try {
    await waitInitialBridgeIfActive();
    const qSym = s.liqTapeScope === "sym" ? s.sym : "ALL";
    const urls = [`/api/liq/tape?sym=${encodeURIComponent(qSym)}&limit=120&min_usd=${minUsd}`];
    if (qSym === "ALL" && s.sym && !isFxSym(s.sym)) {
      urls.push(`/api/liq/tape?sym=${encodeURIComponent(s.sym)}&limit=40&min_usd=${minUsd}`);
    }
    const resps = await Promise.all(urls.map((u) => fetchTerminal(u).then((r) => r.json()).catch(() => null)));
    const combined: LiqTapeEvent[] = [];
    for (const j of resps) if (j?.ok && Array.isArray(j.events)) combined.push(...j.events);
    if (combined.length) {
      let newestTxt: string | null = null;
      if (s.liqTapeSeeded) {
        const freshest = combined
          .filter((ev) => ev.t > prevTopTs && ev.usd >= minUsd && (s.liqTapeScope === "all" || ev.sym === s.sym))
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
  } catch {} finally {
    liqTapeInFlight = false;
  }
}

export async function loadIcebergs() {
  const s = useTerminalStore.getState();
  const reqSym = s.sym;
  const minUsd = Math.max(5000, Number(s.iceThreshUsd || 5000));
  const reqKey = `${reqSym}:${minUsd}`;
  if (iceReq?.key === reqKey) return;
  iceReq?.controller.abort();
  const controller = new AbortController();
  iceReq = { key: reqKey, controller };
  try {
    await waitInitialBridgeIfActive();
    if (iceReq?.controller !== controller) return;
    const resp = await fetchTerminal(`/api/liq/icebergs?sym=${encodeURIComponent(reqSym)}&limit=100&min_usd=${minUsd}`, { signal: controller.signal });
    const j = await resp.json();
    if (j?.ok && iceReq?.controller === controller && reqSym === useTerminalStore.getState().sym && Array.isArray(j.events)) {
      useTerminalStore.getState().addIcebergEvents(j.events, useTerminalStore.getState().iceSeeded);
      useTerminalStore.setState({ iceSeeded: true });
      _chartHooks?.onRedrawOverlay();
    }
  } catch {} finally {
    if (iceReq?.controller === controller) iceReq = null;
  }
}

export async function loadDeepTrades() {
  const s = useTerminalStore.getState();
  const reqSym = s.sym;
  const minUsd = Math.max(5000, Number(s.deepTradesMinUsd || 15000));
  const reqKey = `${reqSym}:${minUsd}`;
  if (deepReq?.key === reqKey) return;
  deepReq?.controller.abort();
  const controller = new AbortController();
  deepReq = { key: reqKey, controller };
  try {
    await waitInitialBridgeIfActive();
    if (deepReq?.controller !== controller) return;
    const resp = await fetchTerminal(`/api/liq/deep-trades?sym=${encodeURIComponent(reqSym)}&limit=100&min_usd=${minUsd}`, { signal: controller.signal });
    const j = await resp.json();
    if (j?.ok && deepReq?.controller === controller && reqSym === useTerminalStore.getState().sym && Array.isArray(j.events)) {
      useTerminalStore.getState().addDeepTradeEvents(j.events, useTerminalStore.getState().deepTradesSeeded);
      useTerminalStore.setState({ deepTradesSeeded: true });
    }
  } catch {} finally {
    if (deepReq?.controller === controller) deepReq = null;
  }
}

export async function loadQuantTelemetry() {
  const s = useTerminalStore.getState();
  const reqSym = s.sym;
  const reqKey = `${reqSym}:${s.tf}:${s.win}`;
  if (quantReq?.key === reqKey) return;
  quantReq?.controller.abort();
  const controller = new AbortController();
  quantReq = { key: reqKey, controller };
  useTerminalStore.setState({ quantLoading: true });
  try {
    const resp = await fetchTerminal(
      `/api/liq/quant?sym=${encodeURIComponent(reqSym)}&tf=${encodeURIComponent(s.tf)}&window=${encodeURIComponent(s.win)}`,
      { signal: controller.signal },
      25_000,
    );
    const j = await resp.json();
    if (quantReq?.controller !== controller || !sameChartQuery(s, useTerminalStore.getState())) return;
    if (j?.ok) {
      useTerminalStore.setState({ quantData: j, quantLoading: false });
    } else {
      useTerminalStore.setState({ quantLoading: false });
    }
  } catch (err: any) {
    if (quantReq?.controller === controller && err?.name !== "AbortError") useTerminalStore.setState({ quantLoading: false });
  } finally {
    if (quantReq?.controller === controller) {
      quantReq = null;
      useTerminalStore.setState({ quantLoading: false });
    }
  }
}

export async function loadDomSnapshot() {
  const s = useTerminalStore.getState();
  const reqSym = s.sym;
  if (domReq?.key === reqSym) return;
  domReq?.controller.abort();
  const controller = new AbortController();
  domReq = { key: reqSym, controller };
  try {
    await waitInitialBridgeIfActive();
    if (domReq?.controller !== controller) return;
    const resp = await fetchTerminal(`/api/liq/dom?sym=${encodeURIComponent(reqSym)}&levels=20`, { signal: controller.signal });
    const j = await resp.json();
    if (domReq?.controller !== controller || reqSym !== useTerminalStore.getState().sym) return;
    if (j?.ok) {
      useTerminalStore.setState({ domSnapshot: j });
    }
  } catch {} finally {
    if (domReq?.controller === controller) domReq = null;
  }
}

export async function loadWhales() {
  const s = useTerminalStore.getState();
  const reqSym = s.sym;
  const scope = s.whalesScope || "sym";
  const minUsd = Math.max(1000, Number(s.whalesMinUsd || 25000));
  const namedOnly = s.whalesFilter === "named" ? "1" : "0";
  const smartOnly = s.whalesFilter === "smart" ? "1" : "0";
  const custom = s.customWhaleRaw || "";
  const reqKey = `${reqSym}:${scope}:${minUsd}:${namedOnly}:${smartOnly}:${custom}`;
  if (whalesReq?.key === reqKey) return;
  whalesReq?.controller.abort();
  const controller = new AbortController();
  whalesReq = { key: reqKey, controller };
  useTerminalStore.setState({ whalesLoading: true });
  try {
    await waitCompanionBridgeIfActive();
    if (whalesReq?.controller !== controller) return;
    const url =
      `/api/liq/whales?sym=${encodeURIComponent(reqSym)}` +
      `&scope=${encodeURIComponent(scope)}` +
      `&min_usd=${minUsd}` +
      `&limit=120` +
      `&named_only=${namedOnly}` +
      `&smart_only=${smartOnly}` +
      `&custom=${encodeURIComponent(custom)}`;
    const resp = await fetchTerminal(url, { signal: controller.signal });
    const j = await resp.json();
    if (whalesReq?.controller !== controller || reqSym !== useTerminalStore.getState().sym) return;
    if (j?.ok) {
      useTerminalStore.setState({ whalesData: j, whalesLoading: false });
      _chartHooks?.onRedrawOverlay();
    } else {
      useTerminalStore.setState({ whalesLoading: false });
    }
  } catch (err: any) {
    if (whalesReq?.controller === controller && err?.name !== "AbortError") {
      useTerminalStore.setState({ whalesLoading: false });
    }
  } finally {
    if (whalesReq?.controller === controller) {
      whalesReq = null;
      useTerminalStore.setState({ whalesLoading: false });
    }
  }
}

export async function loadGexLevels() {
  const s = useTerminalStore.getState();
  const reqSym = s.sym;
  if (gexReq?.key === reqSym) return;
  gexReq?.controller.abort();
  const controller = new AbortController();
  gexReq = { key: reqSym, controller };
  try {
    await waitCompanionBridgeIfActive();
    if (gexReq?.controller !== controller) return;
    const resp = await fetchTerminal(`/api/liq/gex?sym=${encodeURIComponent(reqSym)}`, { signal: controller.signal });
    const j = await resp.json();
    if (gexReq?.controller !== controller || reqSym !== useTerminalStore.getState().sym) return;
    if (j?.ok) {
      useTerminalStore.setState({ gexData: j });
      _chartHooks?.onEngineOrPinChanged();
    }
  } catch {} finally {
    if (gexReq?.controller === controller) gexReq = null;
  }
}

let sweepTimingReq: { key: string; controller: AbortController } | null = null;
let sweepRadarAbort: AbortController | null = null;
let bosRadarAbort: AbortController | null = null;
const _alertedSweepStages = new Map<string, number>();
const _alertedBosKeys = new Set<string>();

export function evaluateBosSignalAlerts() {
  const s = useTerminalStore.getState();
  if (!s.bosAlertsOn) return;
  const minLiqUsd = s.linkThresholds ? Math.max(50000, Number(s.globalMinUsd || 0)) : 50000;
  const pushToast = (key: string, stage: "watch" | "confirm", side: "buy" | "sell", title: string, subtitle: string, sym: string) => {
    if (_alertedBosKeys.has(key)) return;
    _alertedBosKeys.add(key);
    playBosSignalChime(stage, side, s.soundAlertsOn, false);
    notifyBrowserSweep(title, subtitle);
    useTerminalStore.setState((cur) => ({
      hitToasts: [
        { id: `${key}:${Date.now()}`, title, subtitle, side: side === "buy" ? "long" : "short", sym, kind: stage === "confirm" ? "bos_confirm" : "bos_watch" },
        ...cur.hitToasts.filter((t) => !t.id.startsWith(key)),
      ].slice(0, 4),
    }));
  };

  // 1. Evaluate current symbol signals & watches
  const sd = s.sigData;
  if (sd?.ok) {
    const tb = Number(sd.totalBars || 0);
    const fx = isFxSym(s.sym);
    for (const w of sd.activeBosWatches || []) {
      const isKiss = w.t === "krj";
      if (!isKiss && fx && w.liqSource !== "fx_stop_pool_estimate") continue;
      if (!isKiss && Number(w.liqUsd || 0) < minLiqUsd) continue;
      if (w.grade !== "A+" && w.grade !== "A") continue;
      const k = `${w.t || "bos"}w:${s.sym}:${w.tf || s.tf}:${w.spikeTs}:${w.side}:${w.formingBreaksWatch ? "brk" : "arm"}`;
      const modeLbl = w.setupMode === "COUNTER_1H" ? "1H COUNTER" : w.setupMode === "KISS_1H" ? "1H KISS" : w.setupMode === "KISS_15M" ? "15M KISS" : (w.t === "lqr" || w.setupMode === "LQR_RECLAIM_15M" || w.setupMode === "RECLAIM") ? "15M RECLAIM" : "15M TREND";
      const vwLbl = w.setupMode === "TREND_SQZ_15M" ? (w.side === "buy" ? "+SD SQZ" : "-SD FLUSH") : (w.side === "buy" ? "-2SD VWAP" : "+2SD VWAP");
      const stateLbl = isKiss ? (w.formingBreaksWatch ? "REJECTING" : "KISSING") : (w.formingBreaksWatch ? "CLOSING BOS" : "WAIT CLOSE BOS");
      const title = `👁 [${w.grade}·${modeLbl}] ${s.sym} ${stateLbl} (${w.side === "buy" ? ">" : "<"} ${fmtPx(w.watchLevel, s.data?.priceStep, s.data?.priceDecimals)})`;
      const sub = isKiss
        ? `Lines ${(w.linesHit || []).join("+")} · RSI ${w.rsi14 ?? "--"} · Vol ${w.volRatio ?? "--"}x · ${w.barsRemaining}m left`
        : `${isFxSym(s.sym) ? "Stop-pool est." : "Liq est."} ${fmtUsd(w.liqUsd)} · ${w.grade === "A+" ? vwLbl : `VWAP ${Number(w.vwapZ || 0).toFixed(1)}σ`} · ${w.barsRemaining} bars left`;
      pushToast(k, "watch", w.side, title, sub, s.sym);
    }
    for (const sig of (sd.signals || []) as FpSignal[]) {
      const isKiss = sig.t === "krj";
      if ((sig.t !== "lqb" && sig.t !== "lqr" && !isKiss) || !sig.isClosed) continue;
      if (!isKiss && fx && sig.liqSource !== "fx_stop_pool_estimate") continue;
      if (!isKiss && Number(sig.liqUsd || 0) < minLiqUsd) continue;
      const barsAgo = tb - 2 - Number(sig.i || 0);
      if (barsAgo > 2) continue;
      const k = `${sig.t}c:${s.sym}:${sig.signalTf || s.tf}:${sig.causalConfirmTs ?? sig.ts}:${sig.side}`;
      const modeLbl = sig.setupMode === "COUNTER_1H" ? "1H COUNTER" : sig.setupMode === "KISS_1H" ? "1H KISS" : sig.setupMode === "KISS_15M" ? "15M KISS" : sig.t === "lqr" ? "15M RECLAIM" : "15M TREND";
      const title = `[${sig.grade || "B"}] ${s.sym} ${modeLbl} ${isKiss ? "Reject" : sig.t === "lqr" ? "Reclaim" : "BOS"} ${sig.side === "buy" ? "long" : "short"}`;
      const sub = isKiss
        ? `Entry ${fmtPx(sig.retestEntry)} · SL ${fmtPx(sig.sl)} · Trail ${sig.trailRule || "BE@+1R · 2.5x ATR"}`
        : `Proposed retest ${fmtPx(sig.retestEntry)} · Stop ${fmtPx(sig.sl)} · 2R ${fmtPx(sig.tp2r)}`;
      pushToast(k, "confirm", sig.side, title, sub, s.sym);
    }
  }

  // 2. Evaluate cross-market BOS Radar
  const br = s.bosRadar;
  if (br?.ok) {
    for (const sig of br.confirmed || []) {
      const sy = sig.sym || s.sym;
      const isKiss = sig.t === "krj";
      if (!isKiss && Number(sig.liqUsd || 0) < minLiqUsd) continue;
      if (sig.grade !== "A+" && sig.grade !== "A") continue;
      const k = `${sig.t || "lqb"}c:${sy}:${sig.tf || sig.signalTf || "15m"}:${sig.causalConfirmTs ?? sig.ts}:${sig.side}`;
      const modeLbl = sig.setupMode === "COUNTER_1H" ? "1H COUNTER" : sig.setupMode === "KISS_1H" ? "1H KISS" : sig.setupMode === "KISS_15M" ? "15M KISS" : sig.t === "lqr" ? "15M RECLAIM" : "15M TREND";
      const title = `[${sig.grade}] ${sy} ${modeLbl} ${isKiss ? "Reject" : sig.t === "lqr" ? "Reclaim" : "BOS"} ${sig.side === "buy" ? "long" : "short"}`;
      const sub = isKiss
        ? `Entry ${fmtPx(sig.retestEntry)} · SL ${fmtPx(sig.sl)} · Trail ${sig.trailRule || "BE@+1R · 2.5x ATR"}`
        : `Proposed retest ${fmtPx(sig.retestEntry)} · Stop ${fmtPx(sig.sl)} · 2R ${fmtPx(sig.tp2r)}`;
      pushToast(k, "confirm", sig.side, title, sub, sy);
    }
    for (const w of br.watches || []) {
      const sy = w.sym || s.sym;
      const isKiss = w.t === "krj";
      if (!isKiss && Number(w.liqUsd || 0) < minLiqUsd) continue;
      if (w.grade !== "A+" && (!isKiss || w.grade !== "A")) continue;
      const k = `${w.t || "bos"}w:${sy}:${w.tf || "15m"}:${w.spikeTs}:${w.side}:${w.formingBreaksWatch ? "brk" : "arm"}`;
      const modeLbl = w.setupMode === "COUNTER_1H" ? "1H COUNTER" : w.setupMode === "KISS_1H" ? "1H KISS" : w.setupMode === "KISS_15M" ? "15M KISS" : (w.t === "lqr" || w.setupMode === "LQR_RECLAIM_15M" || w.setupMode === "RECLAIM") ? "15M RECLAIM" : "15M TREND";
      const stateLbl = isKiss ? (w.formingBreaksWatch ? "REJECTING" : "KISSING") : (w.formingBreaksWatch ? "CLOSING BOS" : "WAIT CLOSE BOS");
      const title = `👁 [${w.grade}·${modeLbl}] ${sy} ${stateLbl} (${w.side === "buy" ? ">" : "<"} ${fmtPx(w.watchLevel)})`;
      const sub = isKiss
        ? `Lines ${(w.linesHit || []).join("+")} · RSI ${w.rsi14 ?? "--"} · Vol ${w.volRatio ?? "--"}x · ${w.barsRemaining}m left`
        : `${w.side === "buy" ? "Long" : "Short"} Liq ${fmtUsd(w.liqUsd)} (Z96=${Number(w.liqZ || 0).toFixed(1)}) · VWAP ${Number(w.vwapZ || 0).toFixed(1)}σ · Click to view ${sy}`;
      pushToast(k, "watch", w.side, title, sub, sy);
    }
  }

  // 3. Evaluate 97-market live Kiss & Reject stream
  for (const w of s.liveKissWatches || []) {
    const sy = w.sym || s.sym;
    if (w.grade !== "A+" && w.grade !== "A") continue;
    const k = `krjw:${sy}:${w.tf || "1h"}:${w.spikeTs}:${w.side}:${w.formingBreaksWatch ? "brk" : "arm"}`;
    const modeLbl = w.setupMode === "KISS_15M" ? "15M KISS" : "1H KISS";
    const stateLbl = w.formingBreaksWatch ? "REJECTING" : "KISSING";
    const title = `👁 [${w.grade}·${modeLbl}] ${sy} ${stateLbl} (${w.side === "buy" ? ">" : "<"} ${fmtPx(w.watchLevel)})`;
    const sub = `Lines ${(w.linesHit || []).join("+")} · RSI ${w.rsi14 ?? "--"} · Vol ${w.volRatio ?? "--"}x · ${w.barsRemaining}m left`;
    pushToast(k, "watch", w.side, title, sub, sy);
  }
  const nowSec = Math.floor(Date.now() / 1000);
  for (const sig of s.liveKissSignals || []) {
    const sy = sig.sym || s.sym;
    const confTs = Number(sig.causalConfirmTs || sig.ts || 0);
    if (nowSec - confTs > 5400) continue;
    const k = `krjc:${sy}:${sig.signalTf || "1h"}:${confTs}:${sig.side}`;
    const modeLbl = sig.setupMode === "KISS_15M" ? "15M KISS" : "1H KISS";
    const title = `[${sig.grade || "A"}] ${sy} ${modeLbl} Reject ${sig.side === "buy" ? "long" : "short"}`;
    const sub = `Entry ${fmtPx(sig.retestEntry)} · SL ${fmtPx(sig.sl)} · Trail ${sig.trailRule || "BE@+1R · 2.5x ATR"}`;
    pushToast(k, "confirm", sig.side, title, sub, sy);
  }
}

let strategySleevesAbort: AbortController | null = null;

export async function loadStrategySleeves(refresh = false) {
  const s = useTerminalStore.getState();
  if (strategySleevesAbort) strategySleevesAbort.abort();
  const controller = new AbortController();
  strategySleevesAbort = controller;
  try {
    const url = `/api/liq/strategy-sleeves?sym=${encodeURIComponent(s.sym)}&lookback_bars=36${refresh ? "&refresh=1" : ""}`;
    const resp = await fetchTerminal(url, { signal: controller.signal }, 25_000);
    const j = await resp.json();
    if (strategySleevesAbort === controller && j?.ok) {
      useTerminalStore.setState({ strategySleeves: j });
    }
  } catch {} finally {
    if (strategySleevesAbort === controller) strategySleevesAbort = null;
  }
}

export async function loadBosRadar() {
  const s = useTerminalStore.getState();
  if (bosRadarAbort) bosRadarAbort.abort();
  const controller = new AbortController();
  bosRadarAbort = controller;
  try {
    const bosTf = s.tf === "5m" || s.tf === "15m" || s.tf === "30m" ? s.tf : "15m";
    const extraSym = !isFxSym(s.sym) && !["SPY", "QQQ", "IWM", "GDX", "IBIT"].includes(s.sym) ? [s.sym] : [];
    const symsList = Array.from(new Set(["BTC", "ETH", "SOL", "DOGE", "XRP", "ADA", "APT", "AAVE", "LINK", "ENA", ...extraSym])).slice(0, 14);
    await hydrateBridgeBosSyms(symsList, bosTf);
    if (bosRadarAbort !== controller) return;
    const url = `/api/liq/bos-radar?syms=${encodeURIComponent(symsList.join(","))}&tf=${encodeURIComponent(bosTf)}&window=3d&model=${s.model}&mode=${encodeURIComponent(s.mode)}`;
    const resp = await fetchTerminal(url, { signal: controller.signal }, 30_000);
    const j = await resp.json();
    if (bosRadarAbort === controller && j?.ok) {
      useTerminalStore.setState({ bosRadar: j });
      evaluateBosSignalAlerts();
    }
  } catch {} finally {
    if (bosRadarAbort === controller) bosRadarAbort = null;
  }
}

export function evaluateSweepZoneAlerts(nowMs: number = Date.now()) {
  const s = useTerminalStore.getState();
  if (!s.sweepAlertsOn) return;
  const leadSec = Number(s.sweepAlertLeadMin || 30) * 60;

  const checkCandidate = (sym: string, z: SweepZonePrediction, compMs: number, baseSpot: number, liveSpot: number | null) => {
    const minZoneUsd = s.linkThresholds ? s.globalMinUsd : 0;
    if (minZoneUsd > 0 && Number(z.zone_usd || 0) < minZoneUsd) return;
    const remSec = computeLiveZoneCountdownSec(z, compMs, baseSpot, liveSpot, s.sweepTimerMode, nowMs);
    const bucketKey = `${sym}:${z.side}:${Math.round(z.wall_price * 100) / 100}`;

    if (remSec === 0) {
      const kNow = `${bucketKey}:NOW`;
      const prev = _alertedSweepStages.get(kNow) || 0;
      if (nowMs - prev > 15 * 60 * 1000) {
        _alertedSweepStages.set(kNow, nowMs);
        playSweepRadarChime("sweeping_now", z.side, s.soundAlertsOn, false);
        const title = `⚡ ${sym} SWEEPING ${z.side.toUpperCase()} ZONE NOW`;
        const pfx = isFxSym(sym) ? "" : "$";
        const dec = sym === useTerminalStore.getState().sym ? useTerminalStore.getState().data?.priceDecimals : undefined;
        const step = sym === useTerminalStore.getState().sym ? useTerminalStore.getState().data?.priceStep : undefined;
        const sub = `${pfx}${fmtPx(z.zone_low, step, dec)}–${pfx}${fmtPx(z.zone_high, step, dec)} (${fmtUsd(z.zone_usd)}) · Check 1m Footprint!`;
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
        const pfx = isFxSym(sym) ? "" : "$";
        const dec = sym === useTerminalStore.getState().sym ? useTerminalStore.getState().data?.priceDecimals : undefined;
        const step = sym === useTerminalStore.getState().sym ? useTerminalStore.getState().data?.priceStep : undefined;
        const sub = `Zone ${pfx}${fmtPx(z.zone_low, step, dec)}–${pfx}${fmtPx(z.zone_high, step, dec)} (${fmtUsd(z.zone_usd)}) · P(4h)=${Math.round(z.sweep_prob["4h"] * 100)}%`;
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
  const reqSym = s.sym;
  const reqKey = `${reqSym}:${s.tf}:${s.win}:${s.model}:${s.mode}`;
  if (sweepTimingReq?.key === reqKey) return;
  sweepTimingReq?.controller.abort();
  const controller = new AbortController();
  sweepTimingReq = { key: reqKey, controller };
  try {
    const url =
      `/api/liq/sweep-timing?sym=${encodeURIComponent(reqSym)}` +
      `&tf=${encodeURIComponent(s.tf)}&window=${encodeURIComponent(s.win)}` +
      `&model=${s.model}&mode=${encodeURIComponent(s.mode)}`;
    const resp = await fetchTerminal(url, { signal: controller.signal });
    const j = await resp.json();
    if (j?.ok && reqSym === useTerminalStore.getState().sym) {
      useTerminalStore.setState({ sweepTiming: j });
      evaluateSweepZoneAlerts();
      _chartHooks?.onRedrawOverlay();
    }
  } catch {} finally {
    if (sweepTimingReq?.controller === controller) sweepTimingReq = null;
  }
}

export async function loadSweepRadar() {
  const s = useTerminalStore.getState();
  if (sweepRadarAbort) sweepRadarAbort.abort();
  const controller = new AbortController();
  sweepRadarAbort = controller;
  useTerminalStore.setState({ sweepRadarLoading: true });
  try {
    const packId = s.sweepRadarPack || "core";
    await waitCompanionBridgeIfActive();
    await hydrateBridgeRadarPack(packId);
    if (sweepRadarAbort !== controller) return;
    const packEntry = RADAR_PACK_OPTIONS.find((p) => p.id === packId) || RADAR_PACK_OPTIONS[0];
    const symsSet = new Set([...(packEntry?.syms || []), s.sym]);
    const symsParam = Array.from(symsSet).slice(0, 20).join(",");
    const url = `/api/liq/sweep-radar?pack=${encodeURIComponent(packId)}&syms=${encodeURIComponent(symsParam)}&model=${s.model}&mode=${encodeURIComponent(s.mode)}`;
    const resp = await fetchTerminal(url, { signal: controller.signal }, 35_000);
    const j = await resp.json();
    if (sweepRadarAbort === controller && j?.ok) {
      useTerminalStore.setState({ sweepRadar: j, sweepRadarLoading: false });
      evaluateSweepZoneAlerts();
    }
  } catch {
    // Handled in finally below so even a 10s internal fetchTerminal timeout resets loading state.
  } finally {
    if (sweepRadarAbort === controller) {
      sweepRadarAbort = null;
      useTerminalStore.setState({ sweepRadarLoading: false });
    }
  }
}

export function disconnectAllWs() {
  stopClientBridgeLoops();
  if (ws) {
    ws._intentional = true;
    try { ws.close(); } catch {}
    ws = null;
  }
  wsBoundKey = "";
  if (wsWatchdogTimer) { clearInterval(wsWatchdogTimer); wsWatchdogTimer = 0; }
  if (wsTickTimer) { clearTimeout(wsTickTimer); wsTickTimer = 0; }
  if (bybitWs) { try { bybitWs.close(); } catch {} bybitWs = null; }
  if (bybitPingTimer) { clearInterval(bybitPingTimer); bybitPingTimer = 0; }
  if (okxWs) { try { okxWs.close(); } catch {} okxWs = null; }
  chartAbort?.abort(); chartAbort = null;
  sigAbort?.abort(); sigAbort = null;
  fpAbort?.abort(); fpFullInFlight = false; fpAbort = null;
  confAbort?.abort(); confAbort = null;
  bosRadarAbort?.abort(); bosRadarAbort = null;
  strategySleevesAbort?.abort(); strategySleevesAbort = null;
  sweepRadarAbort?.abort(); sweepRadarAbort = null;
  sweepTimingReq?.controller.abort(); sweepTimingReq = null;
  liveStatsRequest?.controller.abort(); liveStatsRequest = null;
  iceReq?.controller.abort(); iceReq = null;
  deepReq?.controller.abort(); deepReq = null;
  quantReq?.controller.abort(); quantReq = null;
  domReq?.controller.abort(); domReq = null;
  whalesReq?.controller.abort(); whalesReq = null;
  gexReq?.controller.abort(); gexReq = null;
}

async function runBounded(tasks: Array<() => Promise<any>>, concurrency = 4) {
  let idx = 0;
  const workers = Array.from({ length: Math.min(concurrency, tasks.length) }, async () => {
    while (idx < tasks.length) {
      const next = tasks[idx++];
      try { await next(); } catch {}
    }
  });
  await Promise.all(workers);
}

export async function loadAll(fit = false) {
  const s = useTerminalStore.getState();
  if (!s.data) clearRealtimeBuffers();
  lastFpSpanKey = "";
  connectWs();
  connectMultiLiqWs();
  await hydrateBridgeForSelection(s.sym, s.tf);
  // Stage 1: warm the primary chart cache + lightweight status/DOM/tape inside Chrome's 6-socket cap.
  const chartReady = loadChart(fit);
  const wave1 = Promise.all([
    chartReady,
    loadLiveEngine(),
    refreshLiveStats(),
    loadDomSnapshot(),
    loadLiqTape(),
  ]);
  await chartReady;
  // Stage 2: run chart-dependent footprint/signals/sweep/quant & radar panels in a bounded 4-socket queue.
  const wave2Tasks: Array<() => Promise<any>> = [
    () => loadSignals(),
    () => loadFootprintBars(),
    () => loadSweepTiming(),
    () => loadStrategySleeves(),
    () => loadConfluence(),
    () => loadQuantTelemetry(),
    () => loadIcebergs(),
    () => loadDeepTrades(),
    () => loadWhales(),
    () => loadGexLevels(),
  ];
  if (!s.sweepRadar && !s.sweepRadarLoading) {
    wave2Tasks.push(() => loadSweepRadar());
  }
  if (!s.bosRadar) {
    wave2Tasks.push(() => loadBosRadar());
  }
  await Promise.all([wave1, runBounded(wave2Tasks, 3)]);
}

export async function toggleExecutionSwitch() {
  const cur = useTerminalStore.getState();
  if (typeof cur.liveEngine?.execution_enabled !== "boolean") throw new Error("Engine status is not available");
  if (cur.liveEngine.execution_control_available === false) throw new Error("Execution controls are disabled in UI-only mode");
  const next = !cur.liveEngine.execution_enabled;
  if (next && (cur.engineError || Date.now() - cur.engineLastReceivedAt > 30_000)) {
    throw new Error("Refresh engine status before enabling execution");
  }
  ++engineRevision; // Invalidate polls started before this operator action.
  const csrfTok = document.querySelector('meta[name="terminal-csrf"]')?.getAttribute("content") || "";
  const resp = await fetchTerminal("/api/liq/live-engine/toggle", {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Terminal-Token": csrfTok },
    body: JSON.stringify({ enabled: next, actor: "ui" }),
  });
  const j = await resp.json();
  if (!resp.ok || !j.ok) throw new Error(j.error || "Could not update execution mode");
  ++engineRevision;
  useTerminalStore.setState({ liveEngine: j, engineLastReceivedAt: Date.now(), engineError: null });
  _chartHooks?.onEngineOrPinChanged();
}

export async function runDryEngineAction(body: Record<string, any>, timeoutMs = 45_000) {
  ++engineRevision;
  const csrfTok = document.querySelector('meta[name="terminal-csrf"]')?.getAttribute("content") || "";
  const resp = await fetchTerminal("/api/liq/live-engine/dry-action", {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Terminal-Token": csrfTok },
    body: JSON.stringify({ actor: "ui", ...body }),
  }, timeoutMs);
  const j = await resp.json();
  if (!resp.ok || !j.ok) throw new Error(j.error || "Dry-run action failed");
  ++engineRevision;
  useTerminalStore.setState({ liveEngine: j, engineLastReceivedAt: Date.now(), engineError: null });
  _chartHooks?.onEngineOrPinChanged();
  return j;
}
