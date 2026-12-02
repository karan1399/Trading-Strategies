import { useTerminalStore } from "../store/terminalStore";
import { DeepTradeEvent, LiqTapeEvent } from "../types/terminal";
import { fmtPx, fmtUsd, niceIcebergStep, tfToSeconds } from "../utils/formatters";

const OKX_CTVAL_FALLBACK: Record<string, number> = {
  BTC: 0.01, ETH: 0.1, SOL: 1, XRP: 100, DOGE: 1000, ADA: 100,
  XAU: 0.001, INJ: 1, SUI: 1, AVAX: 1, LINK: 1, BNB: 0.01,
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
let liveBarTs = 0;
let formingBar: { time: number; open: number; high: number; low: number; close: number } | null = null;
let liveRafPending = false;
let overlayRafPending = false;
let lastAggTradeMs = 0;
let wsTickTimer = 0;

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
    if (liveBarTs && nowBucket !== liveBarTs) liveLadderMap.clear();
    liveBarTs = nowBucket;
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
let deepAbort: AbortController | null = null;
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
  liveBookDepth.clear();
  liveTapeBuckets.clear();
  formingBar = null;
  lastAggTradeMs = 0;
  lastFpSpanKey = "";
}

function renderLiveLadderToStore() {
  const s = useTerminalStore.getState();
  if (!s.showFpDrawer) return;
  const rows: { price: number; bid: number; ask: number; delta: number; total: number }[] = [];
  let netDelta = 0;
  for (const [px, { bid, ask }] of liveLadderMap.entries()) {
    rows.push({ price: px, bid, ask, delta: ask - bid, total: bid + ask });
    netDelta += ask - bid;
  }
  rows.sort((a, b) => b.price - a.price);
  useTerminalStore.setState({
    liveDelta: netDelta,
    ladderView: {
      modeLbl: "LIVE BAR",
      subtitle: `${s.sym}USDT ${s.tf.toUpperCase()} Live Forming (step ${s.liveFpTick})`,
      finNote: null,
      rows,
    },
  });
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
  const bkt = (p: number) => Number((Math.round(p / step) * step).toFixed(8));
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

  // Deep Trade sub-second ingestion (aggressive sweep/block print)
  if (usd >= s.deepThreshUsd) {
    const aggrSide: "buy" | "sell" = passiveSide === "buy" ? "sell" : "buy";
    const step = niceIcebergStep(px);
    const bpx = Number((Math.round(px / step) * step).toFixed(8));
    const depthUsd = liveBookDepth.get(`${venue}:${sym}:${passiveSide}:${bpx}`) || 0;
    const dt: DeepTradeEvent = {
      id: `dt:${venue}:${sym}:${tMs}:${aggrSide}:${Math.round(usd)}`,
      t: tMs,
      sym,
      venue,
      side: aggrSide,
      passiveSide,
      price: px,
      qty,
      usd: Number(usd.toFixed(2)),
      clipMult: 0,
      depthUsd: Number(depthUsd.toFixed(2)),
      tag: depthUsd > 0 ? "ABSORBED" : "SWEEP",
    };
    s.addDeepTrades([dt]);
  }

  const step = niceIcebergStep(px);
  const bpx = Number((Math.round(px / step) * step).toFixed(8));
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

export function connectMultiLiqWs() {
  const s = useTerminalStore.getState();
  if (bybitWs) { try { bybitWs.close(); } catch {} bybitWs = null; }
  if (bybitPingTimer) { clearInterval(bybitPingTimer); bybitPingTimer = 0; }
  const activePair = `${s.sym.replace(/USDT$/, "")}USDT`;
  const activeOkxInst = `${s.sym.replace(/USDT$/, "")}-USDT-SWAP`;
  const bSyms = Array.from(new Set([
    activePair, "BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "DOGEUSDT", "INJUSDT", "SUIUSDT", "XAUUSDT",
  ]));
  try {
    const bws = new WebSocket("wss://stream.bybit.com/v5/public/linear");
    bybitWs = bws;
    bws.onopen = () => {
      if (bybitWs !== bws) return;
      bws.send(JSON.stringify({
        op: "subscribe",
        args: [...bSyms.map((x) => `allLiquidation.${x}`), `publicTrade.${activePair}`, `orderbook.50.${activePair}`],
      }));
      bybitPingTimer = window.setInterval(() => {
        if (bws.readyState === WebSocket.OPEN) { try { bws.send(JSON.stringify({ op: "ping" })); } catch {} }
      }, 20000);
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
          { channel: "trades", instId: activeOkxInst },
          { channel: "books5", instId: activeOkxInst },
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
  if (ws) { ws._intentional = true; try { ws.close(); } catch {} ws = null; }
  if (wsWatchdogTimer) { clearInterval(wsWatchdogTimer); wsWatchdogTimer = 0; }
  const bsym = (s.sym + (s.sym.endsWith("USDT") ? "" : "USDT")).toLowerCase();
  useTerminalStore.setState({ wsStatus: "CONNECTING" });
  liveLadderMap.clear();

  const streams = `${bsym}@bookTicker/${bsym}@aggTrade/${bsym}@kline_${s.tf}/${bsym}@markPrice@1s/${bsym}@forceOrder/!forceOrder@arr/${bsym}@depth20@100ms`;
  try {
    const sock: any = new WebSocket(`wss://fstream.binance.com/stream?streams=${streams}`);
    ws = sock;
    sock.onopen = () => {
      if (ws !== sock) return;
      lastWsMsgMs = Date.now();
      useTerminalStore.setState({ wsStatus: "WS LIVE" });
      wsWatchdogTimer = window.setInterval(() => {
        if (ws !== sock) { clearInterval(wsWatchdogTimer); wsWatchdogTimer = 0; return; }
        if (sock.readyState === WebSocket.OPEN && Date.now() - lastWsMsgMs > 12000) {
          useTerminalStore.setState({ wsStatus: "STALE" });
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
        const tMs = Number(msg.T || msg.E || Date.now());
        if (px > 0 && qty > 0) {
          lastAggTradeMs = Date.now();
          applyRealtimePriceTick(px, true);
          ingestRealtimeIcebergTrade("binance", cur.sym, msg.m ? "buy" : "sell", px, qty, tMs);
        }
        const tick = cur.fpData?.fpTick || cur.liveFpTick || 0.05;
        if (px > 0 && qty > 0 && tick > 0) {
          const rpx = Number((Math.round(px / tick) * tick).toFixed(6));
          const cell = liveLadderMap.get(rpx) || { bid: 0, ask: 0 };
          if (msg.m) cell.bid += qty; else cell.ask += qty;
          liveLadderMap.set(rpx, cell);
          if (!wsTickTimer) {
            wsTickTimer = window.setTimeout(() => {
              wsTickTimer = 0;
              const stNow = useTerminalStore.getState();
              if (stNow.replayBarIdx < 0 && stNow.selectedSigIdx < 0) renderLiveLadderToStore();
              if (stNow.chartType !== "candles") scheduleOverlayRedraw();
            }, 120);
          }
        }
        return;
      }
      const k = msg.k;
      if (!k) return;
      const barSec = Math.floor(k.t / 1000);
      if (liveBarTs && barSec !== liveBarTs) liveLadderMap.clear();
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
    };
    sock.onclose = () => {
      if (sock._intentional || ws !== sock) return;
      useTerminalStore.setState({ wsStatus: "RECONNECTING" });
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
  const mySeq = ++chartSeq;
  if (chartAbort) chartAbort.abort();
  chartAbort = new AbortController();
  if (!silent) useTerminalStore.setState({ syncing: true });
  try {
    const resp = await fetch(`/api/liq/chart?sym=${encodeURIComponent(s.sym)}&tf=${s.tf}&window=${s.win}&model=${s.model}&mode=${s.mode}`, { signal: chartAbort.signal });
    const d = await resp.json();
    if (mySeq !== chartSeq || !d.ok) return;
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
      liveBarTs = formingBar.time;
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
  if (fpAbort) fpAbort.abort();
  fpAbort = new AbortController();
  let q = `/api/liq/fp?sym=${encodeURIComponent(s.sym)}&tf=${s.tf}&window=${s.win}&model=${s.model}&mode=${s.mode}`;
  if (startTs !== undefined && endTs !== undefined) q += `&start=${startTs}&end=${endTs}`;
  try {
    const resp = await fetch(q, { signal: fpAbort.signal });
    const j = await resp.json();
    if (j.ok) {
      const cur = useTerminalStore.getState();
      const nextFp = !cur.fpData || startTs === undefined
        ? { fpTick: j.fpTick, fpSource: j.fpSource, coveredBars: j.coveredBars, bars: j.bars || {} }
        : {
            ...cur.fpData,
            bars: { ...cur.fpData.bars, ...(j.bars || {}) },
            coveredBars: Object.keys({ ...cur.fpData.bars, ...(j.bars || {}) }).length,
          };
      useTerminalStore.setState({ fpData: nextFp, liveFpTick: j.fpTick > 0 ? j.fpTick : cur.liveFpTick });
      _chartHooks?.onRedrawOverlay();
    }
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
  const spanKey = `${s.sym}|${s.tf}|${sTs}|${eTs}`;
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

export async function loadDeepTrades() {
  const s = useTerminalStore.getState();
  if (deepAbort) deepAbort.abort();
  deepAbort = new AbortController();
  const reqSym = s.sym;
  const minUsd = Math.max(5000, Number(s.deepThreshUsd || 25000));
  try {
    const resp = await fetch(`/api/liq/deep-trades?sym=${encodeURIComponent(reqSym)}&limit=100&min_usd=${minUsd}`, { signal: deepAbort.signal });
    const j = await resp.json();
    if (j?.ok && reqSym === useTerminalStore.getState().sym && Array.isArray(j.events)) {
      useTerminalStore.getState().addDeepTrades(j.events);
      _chartHooks?.onRedrawOverlay();
    }
  } catch {}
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

export async function loadAll(fit = false) {
  const s = useTerminalStore.getState();
  if (!s.data) clearRealtimeBuffers();
  lastFpSpanKey = "";
  connectWs();
  connectMultiLiqWs();
  const tasks: Promise<any>[] = [
    loadChart(fit),
    loadSignals(),
    loadConfluence(),
    loadLiveEngine(),
    loadLiqTape(),
    loadIcebergs(),
    loadDomSnapshot(),
    loadDeepTrades(),
    loadGexLevels(),
  ];
  if (s.chartType !== "candles") tasks.push(loadFootprintBars());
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
