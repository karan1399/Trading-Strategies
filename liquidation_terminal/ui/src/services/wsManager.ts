import { fetchTerminal, isEngineSnapshotFresh, reportApiHealth, sameChartQuery, shouldSyncBrowserZ2 } from "./terminalApi";
import { hydrateBridgeBosSyms, hydrateBridgeForSelection, hydrateBridgeRadarPack, stopClientBridgeLoops, waitCompanionBridgeIfActive, waitInitialBridgeIfActive } from "./clientLiveBridge";
import { RealtimeBook, isNewAggregateTrade, scaleDepthLevels, spotFallbackPriceScale, visionWsSymbol } from "../utils/realtimeBook";
import { readDismissedTradeSpikes, rememberDismissedTradeSpike, useTerminalStore } from "../store/terminalStore";
import { ASSET_META, FpBarEntry, FpSignal, isFxSym, isZ2EligibleCryptoSym, LaddersPayload, LiqTapeEvent, RADAR_PACK_OPTIONS, SweepZonePrediction } from "../types/terminal";
import { applyAuthoritativeZ2Snapshot, isZ2AllowlistedPair, resolveDbTradeOutcomeStatus, SL_ATR_MULT, SQZ_SL_ATR_MULT, TP_R_MULTIPLE, TRADE_LOG_STORAGE_KEY, Z2_ALLOWLIST_ENABLED } from "../utils/liquidationSpikeSignal";
import type { TradeSpikeSignal } from "../utils/liquidationSpikeSignal";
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
let formingBarOpenAuthoritative = false;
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
    const lastCandle = s.data?.sym === s.sym && s.data?.tf === s.tf ? s.data?.candles?.[s.data.candles.length - 1] : null;
    if (lastCandle && Number(lastCandle.time) === nowBucket && Number(lastCandle.open) > 0) {
      formingBar = {
        time: nowBucket,
        open: Number(lastCandle.open),
        high: Math.max(Number(lastCandle.high || px), px),
        low: Math.min(Number(lastCandle.low || px), px),
        close: px,
      };
      formingBarOpenAuthoritative = true;
    } else {
      // Seed bar open from prior close on clean rollover until REST/WS kline confirms authoritative open.
      const prevClose = formingBar && nowBucket === formingBar.time + tfSec
        ? formingBar.close
        : (lastCandle && nowBucket === Number(lastCandle.time) + tfSec && Number(lastCandle.close) > 0 ? Number(lastCandle.close) : px);
      formingBar = {
        time: nowBucket,
        open: prevClose,
        high: expandWick ? Math.max(prevClose, px) : px,
        low: expandWick ? Math.min(prevClose, px) : px,
        close: px,
      };
      formingBarOpenAuthoritative = false;
    }
    if (nowBucket !== liveBarTs) resetFormingLadderForBar(nowBucket, true);
  } else {
    if (!formingBarOpenAuthoritative) {
      const lastCandle = s.data?.sym === s.sym && s.data?.tf === s.tf ? s.data?.candles?.[s.data.candles.length - 1] : null;
      if (lastCandle && Number(lastCandle.time) === formingBar.time && Number(lastCandle.open) > 0) {
        formingBar.open = Number(lastCandle.open);
        formingBar.high = Math.max(formingBar.high, Number(lastCandle.high || px), px);
        formingBar.low = Math.min(formingBar.low, Number(lastCandle.low || px), px);
        formingBarOpenAuthoritative = true;
      }
    }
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
let whaleBookmapReq: { key: string; controller: AbortController } | null = null;
let entityFlowReq: { key: string; controller: AbortController } | null = null;
let laddersReq: { key: string; controller: AbortController } | null = null;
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
  liveBubbleClusters.clear();
  formingBar = null;
  formingBarOpenAuthoritative = false;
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

const liveBubbleClusters = new Map<string, {
  venue: string;
  sym: string;
  aggrSide: "buy" | "sell";
  passiveSide: "buy" | "sell";
  firstTs: number;
  lastTs: number;
  usd: number;
  qty: number;
  wPx: number;
  ticks: number;
  minPx: number;
  maxPx: number;
}>();

function ingestRealtimeBubblePrint(
  venue: string,
  sym: string,
  passiveSide: "buy" | "sell",
  px: number,
  qty: number,
  tMs: number,
) {
  const s = useTerminalStore.getState();
  if (sym !== s.sym || !(px > 0) || !(qty > 0)) return;
  const aggrSide: "buy" | "sell" = passiveSide === "buy" ? "sell" : "buy";
  const usd = px * qty;
  const step = niceIcebergStep(px);
  const bpx = binPriceHalfUp(px, step, 8);
  const sliceMs = Math.floor(tMs / 1500) * 1500;
  const key = `${venue}:${sym}:${aggrSide}:${sliceMs}:${bpx}`;
  let cl = liveBubbleClusters.get(key);
  if (!cl) {
    cl = {
      venue,
      sym,
      aggrSide,
      passiveSide,
      firstTs: tMs,
      lastTs: tMs,
      usd: 0,
      qty: 0,
      wPx: 0,
      ticks: 0,
      minPx: px,
      maxPx: px,
    };
    liveBubbleClusters.set(key, cl);
    if (liveBubbleClusters.size > 240) {
      const oldest = liveBubbleClusters.keys().next().value;
      if (oldest) liveBubbleClusters.delete(oldest);
    }
  }
  cl.usd += usd;
  cl.qty += qty;
  cl.wPx += px * qty;
  cl.lastTs = Math.max(cl.lastTs, tMs);
  cl.ticks += 1;
  cl.minPx = Math.min(cl.minPx, px);
  cl.maxPx = Math.max(cl.maxPx, px);

  const minBubbleUsd = Math.max(12_000, s.bubbleMinUsd > 0 ? Math.min(s.bubbleMinUsd, 25_000) : 15_000);
  if (cl.usd < minBubbleUsd) return;

  const avgPx = cl.wPx / Math.max(cl.qty, 1e-12);
  const depthUsd = liveBookDepth.get(`${venue}:${sym}:${passiveSide}:${bpx}`) || 0;
  const spanBps = avgPx > 0 ? Number((((cl.maxPx - cl.minPx) / avgPx) * 10000).toFixed(2)) : 0;
  const tag = depthUsd >= cl.usd * 0.75 ? "ABSORBED" : (cl.ticks >= 6 || spanBps >= 1.2) ? "SWEEP" : "BLOCK";
  s.addDeepTradeEvents([{
    id: `ws:${venue}:${sym}:${aggrSide}:${sliceMs}:${Number(bpx.toFixed(6))}`,
    t: cl.lastTs,
    sym,
    venue,
    side: aggrSide,
    passiveSide,
    price: Number(avgPx.toFixed(6)),
    qty: Number(cl.qty.toFixed(4)),
    usd: Math.round(cl.usd),
    clipMult: 0,
    zScore: 0,
    pctRank: 96,
    ticksCount: cl.ticks,
    spanBps,
    impactScore: Math.min(99, Math.round(60 + Math.log10(Math.max(cl.usd, 1000)) * 6)),
    instTier: cl.usd >= 500_000 ? "MEGA" : cl.usd >= 100_000 ? "WHALE" : "INST",
    depthUsd: Math.round(depthUsd),
    tag,
  }], false);
  scheduleOverlayRedraw();
}

export function ingestRealtimeIcebergTrade(
  venue: string,
  sym: string,
  passiveSide: "buy" | "sell",
  px: number,
  qty: number,
  tMs: number,
) {
  ingestRealtimeBubblePrint(venue, sym, passiveSide, px, qty, tMs);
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
      formingBarOpenAuthoritative = false;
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
    formingBarOpenAuthoritative = false;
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
      const kOpen = parseFloat(k.o) * spotPxMult;
      const keepAggClose = formingBar?.time === barSec && Date.now() - lastAggTradeMs < 350;
      formingBar = {
        time: barSec,
        open: kOpen,
        high: Math.max(parseFloat(k.h) * spotPxMult, formingBar?.time === barSec ? formingBar.high : 0),
        low: Math.min(parseFloat(k.l) * spotPxMult, formingBar?.time === barSec ? formingBar.low : Infinity),
        close: keepAggClose && formingBar ? formingBar.close : parseFloat(k.c) * spotPxMult,
      };
      formingBarOpenAuthoritative = kOpen > 0;
      flushLiveCandleRaf();
      scheduleOverlayRedraw();
    };
    sock.onclose = () => {
      if (sock._intentional || ws !== sock) return;
      const neverReceivedTick = Date.now() - lastWsMsgMs > 15_000;
      if ((!openedOnce || neverReceivedTick) && !usingSpotFallback) {
        fstreamBlockedUntil = Date.now() + WS_BLOCK_TTL_MS;
        wsBoundKey = "";
        setTimeout(() => { if (ws === sock) connectWs(); }, 150);
        return;
      }
      useTerminalStore.setState({ wsStatus: "RECONNECTING" });
      wsBoundKey = "";
      void refreshLiveStats();
      setTimeout(() => { if (ws === sock) connectWs(); }, 900);
    };
    sock.onerror = () => {
      if (ws === sock) {
        useTerminalStore.setState({ wsStatus: "REST ONLY" });
        void refreshLiveStats();
      }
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
        const restOpen = Number(lastC.open);
        if (Number.isFinite(restOpen) && restOpen > 0) {
          formingBar.open = restOpen;
          formingBarOpenAuthoritative = true;
        }
        formingBar.high = Math.max(formingBar.high, Number(lastC.high));
        formingBar.low = Math.min(formingBar.low, Number(lastC.low));
        lastC.open = formingBar.open;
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
        formingBarOpenAuthoritative = Number(lastC.open) > 0;
      }
      if (!liveBarTs) liveBarTs = formingBar.time;
    }
    const nextLivePx = keepLiveBar && formingBar ? formingBar.close : d.lastPrice;
    useTerminalStore.setState((current) => ({
      data: d,
      chartError: null,
      livePrice: nextLivePx,
      lastCandleOpen: formingBar ? formingBar.open : (lastC ? Number(lastC.open) : null),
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
let consecutiveEngineFailures = 0;

export function loadLiveEngine(): Promise<void> {
  if (engineRequest) return engineRequest;
  const revision = engineRevision;
  engineRequest = (async () => {
    try {
      let liveEngine: any;
      try {
        const resp = await fetchTerminal("/api/liq/live-engine", {}, 20_000);
        liveEngine = await resp.json();
      } catch {
        const resp = await fetchTerminal("/api/liq/live-engine", {}, 20_000);
        liveEngine = await resp.json();
      }
      if (revision !== engineRevision) return;
      const incomingRev = typeof liveEngine?.ledger_revision === "number" && Number.isFinite(liveEngine.ledger_revision)
        ? liveEngine.ledger_revision
        : undefined;
      if (incomingRev !== undefined && incomingRev < lastAppliedLedgerRevision) return;
      consecutiveEngineFailures = 0;
      const curState = useTerminalStore.getState();
      const unavailSyms: string[] = Array.isArray(liveEngine?.unavailable_broker_syms) ? liveEngine.unavailable_broker_syms : [];
      if (liveEngine?.mt5_status?.connected && unavailSyms.includes(curState.sym)) {
        for (const ep of ["/api/liq/live", "/api/liq/dom", "/api/liq/chart", "/api/liq/signals", "/api/liq/quant", "/api/liq/sweep-timing", "/api/liq/fp", "/api/liq/ladders"]) {
          reportApiHealth(ep, undefined);
        }
        useTerminalStore.getState().setSym("BTC");
        void loadAll(true);
      }
      useTerminalStore.setState({ liveEngine, engineLastReceivedAt: Date.now(), engineError: null });
      if (Array.isArray(liveEngine?.z2_trades)) reconcileLocalSignalsWithBackendZ2(liveEngine.z2_trades, incomingRev);
      _chartHooks?.onEngineOrPinChanged();
    } catch (error) {
      if (revision === engineRevision) {
        consecutiveEngineFailures++;
        const hasCached = Boolean(useTerminalStore.getState().liveEngine);
        if (!hasCached || consecutiveEngineFailures >= 2) {
          useTerminalStore.setState({ engineError: error instanceof Error ? error.message : "Engine unavailable" });
        }
      }
    } finally {
      engineRequest = null;
    }
  })();
  return engineRequest;
}

let dryTickInFlight = false;
const Z2_SYNC_ENDPOINT = "/api/liq/z2-sync";
const Z2_SYNC_RETRY_DELAYS = [2_000, 5_000, 15_000];
let z2SyncInFlight = false;
let z2SyncPending: { signals: TradeSpikeSignal[]; revision: number } | null = null;
let z2SyncFailures = 0;
let z2SyncRetryTimer: ReturnType<typeof setTimeout> | undefined;

let lastAppliedLedgerRevision = 0;

export function reconcileLocalSignalsWithBackendZ2(z2Trades: any[], ledgerRevision?: number) {
  if (!Array.isArray(z2Trades)) return;
  const st0 = useTerminalStore.getState();
  const res = applyAuthoritativeZ2Snapshot(st0.tradeSpikeSignals, z2Trades, {
    ledgerRevision,
    lastRevision: lastAppliedLedgerRevision,
    narrCfg: st0.macroNarrativeConfig,
    regMap: st0.tradeSpikeRegime || {},
    isEligibleSym: isZ2EligibleCryptoSym,
  });
  if (!res.accepted) return;
  lastAppliedLedgerRevision = res.nextRevision;
  if (res.dirty) {
    const now = Math.floor(Date.now() / 1000);
    const existing = new Set(st0.tradeSpikeSignals.map((signal) => signal.id));
    const dismissed = readDismissedTradeSpikes();
    const alerts = st0.liveEngine?.z2SignalWriter === "backend" && st0.replayBarIdx < 0
      ? res.nextSignals.filter((signal) => signal.tradeStatus === "RUNNING" &&
          now - signal.confirmedAt >= 0 && now - signal.confirmedAt <= 120 &&
          !existing.has(signal.id) && !dismissed.has(signal.id))
      : [];
    for (const signal of alerts) rememberDismissedTradeSpike(signal.id);
    useTerminalStore.setState({
      tradeSpikeSignals: res.nextSignals,
      tradeSpikeAlerts: [...alerts.map((signal) => ({ signal, seenAt: now })), ...st0.tradeSpikeAlerts].slice(0, 3),
    });
    if (alerts.length && st0.tradeSpikeSound) playBosSignalChime("confirm", alerts[0].side === "long" ? "buy" : "sell", true);
    try { localStorage.setItem(TRADE_LOG_STORAGE_KEY, JSON.stringify(res.nextSignals)); } catch {}
  }
}

export function syncZ2SignalsToBackend(signals = useTerminalStore.getState().tradeSpikeSignals) {
  z2SyncPending = { signals: signals.slice(0, 500), revision: engineRevision };
  if (z2SyncRetryTimer === undefined) void flushZ2Sync();
}

export function retryZ2Sync() {
  clearTimeout(z2SyncRetryTimer);
  z2SyncRetryTimer = undefined;
  z2SyncFailures = 0;
  return flushZ2Sync();
}

async function flushZ2Sync() {
  if (z2SyncInFlight || !z2SyncPending) return;
  const batch = z2SyncPending;
  z2SyncPending = null;
  const { liveEngine } = useTerminalStore.getState();
  if (batch.revision !== engineRevision || !shouldSyncBrowserZ2(liveEngine?.z2SignalWriter, batch.signals.length)) {
    reportApiHealth(Z2_SYNC_ENDPOINT);
    z2SyncFailures = 0;
    return;
  }
  z2SyncInFlight = true;
  const startEngineRev = engineRevision;
  let synced = false;
  try {
    const csrfTok = document.querySelector('meta[name="terminal-csrf"]')?.getAttribute("content") || "";
    const resp = await fetchTerminal(Z2_SYNC_ENDPOINT, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Terminal-Token": csrfTok },
      body: JSON.stringify({ signals: batch.signals }),
    }, 25_000);
    const j = await resp.json();
    if (startEngineRev !== engineRevision) {
      synced = true;
      return;
    }
    const incRev = typeof j?.ledger_revision === "number" && Number.isFinite(j.ledger_revision) ? j.ledger_revision : undefined;
    if (incRev !== undefined && incRev < lastAppliedLedgerRevision) {
      synced = true;
      return;
    }
    if (j.z2SignalWriter !== "backend") {
      useTerminalStore.setState({
        dryPnlTick: {
          ts: Date.now(),
          marks: j.marks && typeof j.marks === "object" ? j.marks : {},
          trades: Array.isArray(j.trades) ? j.trades : [],
          summary: j.summary || null,
          z2_trades: Array.isArray(j.z2_trades) ? j.z2_trades : [],
          z2_asset_stats: Array.isArray(j.z2_asset_stats) ? j.z2_asset_stats : [],
        },
      });
    }
    if (Array.isArray(j.z2_trades)) reconcileLocalSignalsWithBackendZ2(j.z2_trades, incRev);
    z2SyncFailures = 0;
    synced = true;
  } catch (error) {
    if (startEngineRev !== engineRevision) {
      synced = true;
      return;
    }
    z2SyncPending ??= batch;
    if (error instanceof TypeError || (error instanceof Error && error.name === "AbortError")) {
      const delay = Z2_SYNC_RETRY_DELAYS[z2SyncFailures++];
      if (delay !== undefined) {
        z2SyncRetryTimer = setTimeout(() => {
          z2SyncRetryTimer = undefined;
          void flushZ2Sync();
        }, delay);
      }
    }
  } finally {
    z2SyncInFlight = false;
    if (synced && z2SyncPending) void flushZ2Sync();
  }
}

export async function loadDryTick() {
  if (dryTickInFlight) return;
  dryTickInFlight = true;
  const startEngineRev = engineRevision;
  try {
    const resp = await fetchTerminal("/api/liq/dry-tick");
    const j = await resp.json();
    if (startEngineRev !== engineRevision) return;
    if (j?.ok) {
      const incRev = typeof j?.ledger_revision === "number" && Number.isFinite(j.ledger_revision) ? j.ledger_revision : undefined;
      if (incRev !== undefined && incRev < lastAppliedLedgerRevision) return;
      const curLe = useTerminalStore.getState().liveEngine;
      const nextTick = {
        ts: Date.now(),
        marks: j.marks && typeof j.marks === "object" ? j.marks : {},
        trades: Array.isArray(j.trades) ? j.trades : [],
        summary: j.summary || null,
        open_positions: Array.isArray(j.open_positions) ? j.open_positions : undefined,
        pending_orders: Array.isArray(j.pending_orders) ? j.pending_orders : undefined,
        mt5_status: j.mt5_status && typeof j.mt5_status === "object" ? j.mt5_status : undefined,
        z2_trades: Array.isArray(j.z2_trades) ? j.z2_trades : [],
        z2_asset_stats: Array.isArray(j.z2_asset_stats) ? j.z2_asset_stats : [],
      };
      const patchState: Record<string, any> = { dryPnlTick: nextTick };
      if (curLe && (j.summary || Array.isArray(j.open_positions))) {
        const nextPos = Array.isArray(j.open_positions) ? j.open_positions : curLe.open_positions;
        const nextSt = j.mt5_status && j.mt5_status.login ? j.mt5_status : curLe.mt5_status;
        const nextSum = j.summary ? { ...(curLe.pnl_summary || {}), ...j.summary } : curLe.pnl_summary;
        patchState.liveEngine = {
          ...curLe,
          open_positions: nextPos,
          pending_orders: Array.isArray(j.pending_orders) ? j.pending_orders : curLe.pending_orders,
          mt5_status: nextSt,
          equity_usd: nextSt?.equity ?? curLe.equity_usd,
          pnl_summary: nextSum,
          mt5_open_floating_usd: j.summary?.mt5_floating_pnl_usd ?? curLe.mt5_open_floating_usd,
        };
      }
      useTerminalStore.setState(patchState);
      if (Array.isArray(j.z2_trades)) reconcileLocalSignalsWithBackendZ2(j.z2_trades, incRev);
    }
  } catch {} finally {
    dryTickInFlight = false;
  }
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
  const minUsd = Math.max(
    10_000,
    Math.min(Number(s.deepTradesMinUsd || 25_000), s.bubbleMinUsd > 0 ? s.bubbleMinUsd : 15_000),
  );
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
      scheduleOverlayRedraw();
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

export async function loadWhaleBookmap(force = false) {
  const s = useTerminalStore.getState();
  const reqSym = s.sym;
  const tf = s.tf || "15m";
  const win = s.win || "3d";
  const minUsd = Math.max(10_000, Number(s.bookmapMinUsd || 250_000));
  const market = s.bookmapMarket || "all";
  const exchange = s.bookmapExchange || "all";
  const bandPct = Number(s.bookmapBandPct ?? 2);
  const reqKey = `${reqSym}:${tf}:${win}:${minUsd}:${market}:${exchange}:${bandPct}`;
  if (!force && whaleBookmapReq?.key === reqKey) return;
  whaleBookmapReq?.controller.abort();
  const controller = new AbortController();
  whaleBookmapReq = { key: reqKey, controller };
  useTerminalStore.setState({ whaleBookmapLoading: true });
  try {
    await waitCompanionBridgeIfActive();
    if (whaleBookmapReq?.controller !== controller) return;
    const url =
      `/api/liq/whale-bookmap?sym=${encodeURIComponent(reqSym)}` +
      `&tf=${encodeURIComponent(tf)}` +
      `&window=${encodeURIComponent(win)}` +
      `&min_usd=${minUsd}` +
      `&market=${encodeURIComponent(market)}` +
      `&exchange=${encodeURIComponent(exchange)}` +
      `&band_pct=${bandPct}`;
    const resp = await fetchTerminal(url, { signal: controller.signal }, 18_000);
    const j = await resp.json();
    if (whaleBookmapReq?.controller !== controller || reqSym !== useTerminalStore.getState().sym) return;
    if (j?.ok) {
      useTerminalStore.setState({ whaleBookmapData: j, whaleBookmapLoading: false });
      _chartHooks?.onRedrawOverlay();
    } else {
      useTerminalStore.setState({ whaleBookmapLoading: false });
    }
  } catch (err: any) {
    if (whaleBookmapReq?.controller === controller && err?.name !== "AbortError") {
      useTerminalStore.setState({ whaleBookmapLoading: false });
    }
  } finally {
    if (whaleBookmapReq?.controller === controller) {
      whaleBookmapReq = null;
      useTerminalStore.setState({ whaleBookmapLoading: false });
    }
  }
}

export async function loadEntityFlow(force = false) {
  const s = useTerminalStore.getState();
  const reqSym = s.sym;
  const reqKey = reqSym;
  if (!force && entityFlowReq?.key === reqKey) return;
  entityFlowReq?.controller.abort();
  const controller = new AbortController();
  entityFlowReq = { key: reqKey, controller };
  useTerminalStore.setState({ entityFlowLoading: true });
  try {
    await waitCompanionBridgeIfActive();
    if (entityFlowReq?.controller !== controller) return;
    const url = `/api/liq/entity-flow?sym=${encodeURIComponent(reqSym)}`;
    const resp = await fetchTerminal(url, { signal: controller.signal }, 18_000);
    const j = await resp.json();
    if (entityFlowReq?.controller !== controller || reqSym !== useTerminalStore.getState().sym) return;
    if (j?.ok) {
      useTerminalStore.setState({ entityFlowData: j, entityFlowLoading: false });
    } else {
      useTerminalStore.setState({ entityFlowLoading: false });
    }
  } catch (err: any) {
    if (entityFlowReq?.controller === controller && err?.name !== "AbortError") {
      useTerminalStore.setState({ entityFlowLoading: false });
    }
  } finally {
    if (entityFlowReq?.controller === controller) {
      entityFlowReq = null;
      useTerminalStore.setState({ entityFlowLoading: false });
    }
  }
}

export async function loadLadders() {
  const s = useTerminalStore.getState();
  const reqSym = s.sym;
  const gran = s.laddersGranularity || "fine";
  const tf = s.tf || "30m";
  const win = s.win || "24h";
  const model = s.model || 1;
  const mode = s.mode || "coin";
  const reqKey = `${reqSym}:${gran}:${tf}:${win}:${model}:${mode}`;
  if (laddersReq?.key === reqKey) return;
  laddersReq?.controller.abort();
  const controller = new AbortController();
  laddersReq = { key: reqKey, controller };
  useTerminalStore.setState({ laddersLoading: true });
  try {
    const url =
      `/api/liq/ladders?sym=${encodeURIComponent(reqSym)}` +
      `&granularity=${encodeURIComponent(gran)}` +
      `&tf=${encodeURIComponent(tf)}` +
      `&window=${encodeURIComponent(win)}` +
      `&model=${model}` +
      `&mode=${encodeURIComponent(mode)}`;
    const resp = await fetchTerminal(url, { signal: controller.signal });
    const j = (await resp.json()) as LaddersPayload;
    if (laddersReq?.controller !== controller || reqSym !== useTerminalStore.getState().sym) return;
    if (j?.ok) {
      useTerminalStore.setState({ laddersData: j, laddersLoading: false });
    } else {
      useTerminalStore.setState({ laddersLoading: false });
    }
  } catch (err: any) {
    if (laddersReq?.controller === controller && err?.name !== "AbortError") {
      useTerminalStore.setState({ laddersLoading: false });
    }
  } finally {
    if (laddersReq?.controller === controller) {
      laddersReq = null;
      useTerminalStore.setState({ laddersLoading: false });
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
  // Exclusive Single Strategy mode: only 30m Liq Z>2 signals track alerts/trades.
  return;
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
  laddersReq?.controller.abort(); laddersReq = null;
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

const WAVE2_RETRY_LOADERS: Record<string, () => Promise<any>> = {
  "/api/liq/signals": () => loadSignals(),
  "/api/liq/fp": () => loadFootprintBars(),
  "/api/liq/confluence": () => loadConfluence(),
  "/api/liq/gex": () => loadGexLevels(),
  "/api/liq/whales": () => loadWhales(),
  "/api/liq/whale-bookmap": () => loadWhaleBookmap(true),
  "/api/liq/ladders": () => Promise.resolve(loadLadders()),
  "/api/liq/sweep-timing": () => loadSweepTiming(),
  "/api/liq/sweep-radar": () => loadSweepRadar(),
};

export async function retryDegradedWave2(apiIssues: ReadonlyArray<{ endpoint: string }>) {
  const retryTasks = apiIssues
    .map((issue) => WAVE2_RETRY_LOADERS[issue.endpoint])
    .filter((fn): fn is () => Promise<any> => Boolean(fn));
  if (retryTasks.length) {
    await runBounded(retryTasks, 3);
  }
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
    () => loadConfluence(),
    () => loadQuantTelemetry(),
    () => loadIcebergs(),
    () => loadDeepTrades(),
    () => loadWhales(),
    () => loadWhaleBookmap(),
    ...(s.sideTab === "whales" && s.whalesView === "entity_flow" ? [() => loadEntityFlow(true)] : []),
    () => loadLadders(),
    () => loadGexLevels(),
  ];
  if (!s.sweepRadar && !s.sweepRadarLoading) {
    wave2Tasks.push(() => loadSweepRadar());
  }
  await Promise.all([wave1, runBounded(wave2Tasks, 3)]);
}

export async function toggleDeltaExecutionSwitch() {
  const cur = useTerminalStore.getState();
  if (cur.liveEngine?.execution_control_available === false) throw new Error("Execution controls are disabled in UI-only mode");
  const next = !Boolean(cur.liveEngine?.delta_execution_enabled);
  const csrfTok = document.querySelector('meta[name="terminal-csrf"]')?.getAttribute("content") || "";
  const resp = await fetchTerminal("/api/liq/delta-engine/toggle", {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Terminal-Token": csrfTok },
    body: JSON.stringify({ enabled: next, actor: "ui" }),
  });
  const j = await resp.json();
  if (!resp.ok || !j.ok) throw new Error(j.error || "Could not update Delta execution mode");
  ++engineRevision;
  useTerminalStore.setState({ liveEngine: j, engineLastReceivedAt: Date.now(), engineError: null });
}

export async function toggleExecutionSwitch() {
  const cur = useTerminalStore.getState();
  if (typeof cur.liveEngine?.execution_enabled !== "boolean") throw new Error("Engine status is not available");
  if (cur.liveEngine.execution_control_available === false) throw new Error("Execution controls are disabled in UI-only mode");
  const next = !cur.liveEngine.execution_enabled;
  if (next && (cur.engineError || !isEngineSnapshotFresh(cur.liveEngine?.updated_at, Date.now()) || (cur.engineLastReceivedAt > 0 && Date.now() - cur.engineLastReceivedAt > 60_000))) {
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

export async function toggleNarrativeAsset(sym: string, enabled: boolean) {
  const csrfTok = document.querySelector('meta[name="terminal-csrf"]')?.getAttribute("content") || "";
  const resp = await fetchTerminal("/api/liq/narrative-toggle", {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Terminal-Token": csrfTok },
    body: JSON.stringify({ sym, enabled }),
  });
  const j = await resp.json();
  if (!resp.ok || !j.ok || !j.config) {
    throw new Error(j?.error || `Could not toggle ${sym}`);
  }
  useTerminalStore.setState({ macroNarrativeConfig: j.config });
  void loadDryTick();
  _chartHooks?.onEngineOrPinChanged();
  return j;
}
