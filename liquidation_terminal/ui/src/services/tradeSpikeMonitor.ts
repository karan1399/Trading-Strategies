import { readDismissedTradeSpikes, rememberDismissedTradeSpike, useTerminalStore } from "../store/terminalStore";
import { ActiveBosWatch, FpSignal, isFxSym, RADAR_PACK_OPTIONS, SYMBOLS } from "../types/terminal";
import {
  LiquidationCandle, PriceCandle, SPIKE_BAR_SECONDS, TREND_BAR_SECONDS, TREND_EMA_PERIOD, SPIKE_SOURCES,
  TradeSpikeSignal, scanLiquidationSpikeSignals,
} from "../utils/liquidationSpikeSignal";
import { scanKissRejectLive } from "../utils/kissRejectSignal";
import { fetchTerminal } from "./terminalApi";
import { ensureSpikeFeedBridged, probeAndDetectClientBridge, waitInitialBridgeIfActive } from "./clientLiveBridge";
import { ensureAudioCtx, playBosSignalChime } from "./audioAlerts";
import { mergeTradeSpikeSignals, nextTradeSpikePoll, TRADE_LOG_LIMIT, TradeSpikeCoverage } from "../utils/tradeSpikeFeed";

const LOG_KEY = "liquidationSpikeTradeLog.v3";
const KISS_LOG_KEY = "kissRejectLog.v1";
const KISS_LOG_LIMIT = 60;
const PUMP_MS = 350;
const MAX_IN_FLIGHT = 2;
const CORE = RADAR_PACK_OPTIONS.find((pack) => pack.id === "core")?.syms ?? [];

type MarketStatus = "pending" | "ready" | "delayed" | "unavailable";
interface MarketScan {
  status: MarketStatus;
  dueAt: number;
  lastCheckedAt: number;
  position: number;
  failures: number;
  inFlight: boolean;
  watches: ReturnType<typeof scanLiquidationSpikeSignals>["watches"];
  kissWatches: (ActiveBosWatch & { sym: string })[];
  trend?: { candles: PriceCandle[]; expiresAt: number };
}

interface ChartFeed<Candle> {
  candles: Candle[];
  generatedAt: number;
  trendCandles?: PriceCandle[];
}

let loadedLog = false;

function hydrateLog() {
  if (loadedLog) return;
  loadedLog = true;
  try {
    const saved = JSON.parse(localStorage.getItem(LOG_KEY) || "[]");
    if (!Array.isArray(saved)) return;
    const rows = saved.filter((item) => typeof item?.id === "string" && typeof item.sym === "string" &&
      (item.side === "long" || item.side === "short") && Number.isFinite(item.confirmedAt) &&
      Object.hasOwn(SPIKE_SOURCES, item.source) &&
      Array.isArray(item.confluence) && item.confluence.length >= 2);
    useTerminalStore.setState({ tradeSpikeSignals: rows.slice(0, TRADE_LOG_LIMIT) });
  } catch {}
  try {
    const savedK = JSON.parse(localStorage.getItem(KISS_LOG_KEY) || "[]");
    if (!Array.isArray(savedK)) return;
    const rowsK = savedK.filter((item) => item?.t === "krj" && typeof item?.sym === "string" && Number.isFinite(item?.ts));
    useTerminalStore.setState({ liveKissSignals: rowsK.slice(0, KISS_LOG_LIMIT) });
  } catch {}
}

async function fetchSpikeFeed(sym: string, signal: AbortSignal): Promise<ChartFeed<LiquidationCandle>> {
  const response = await fetchTerminal(`/api/liq/spike-feed?sym=${encodeURIComponent(sym)}`, { signal });
  if (!response.ok) throw new Error(`Spike feed error ${response.status}`);
  const feed = await response.json();
  if (!feed.ok || feed.stale || !Array.isArray(feed.candles) || !feed.candles.length ||
      !Array.isArray(feed.trendCandles) || !Number.isFinite(feed.generatedAt)) {
    throw new Error("Spike feed unavailable");
  }
  return feed;
}

function cacheTrend(market: MarketScan, rawTrend: readonly PriceCandle[], generatedAt: number, now: number) {
  const candles = rawTrend.filter((bar) => bar.time + TREND_BAR_SECONDS <= generatedAt)
    .map(({ time, open, high, low, close, qvol }) => ({ time, open, high, low, close, qvol }));
  const nextClose = (Math.floor(generatedAt / TREND_BAR_SECONDS) + 1) * TREND_BAR_SECONDS;
  const latestClose = (candles.at(-1)?.time ?? 0) + TREND_BAR_SECONDS;
  market.trend = {
    candles,
    expiresAt: candles.length >= TREND_EMA_PERIOD && latestClose + TREND_BAR_SECONDS <= generatedAt ? now + 60 : nextClose,
  };
  return candles;
}

function readFreshWorkspaceFeed(sym: string, now: number): ChartFeed<LiquidationCandle> | null {
  const d = useTerminalStore.getState().data;
  return !d?.stale && d?.sym === sym && d.tf === "15m" && d.window === "7d" && d.model === 1 && d.mode === "coin" &&
    Array.isArray(d.candles) && d.candles.length > 0 && now - d.generatedAt <= 10 ? d : null;
}

function updateLog(signals: TradeSpikeSignal[], startedAt: number, now: number, allowAlert: boolean) {
  const state = useTerminalStore.getState();
  const dismissed = readDismissedTradeSpikes();
  const existingAlertIds = new Set(state.tradeSpikeAlerts.map((a) => a.signal.id));
  const { log, fresh } = mergeTradeSpikeSignals(state.tradeSpikeSignals, signals, startedAt, now, dismissed);
  if (log === state.tradeSpikeSignals) return;
  const alerts = (allowAlert && state.replayBarIdx < 0 ? fresh : [])
    .filter((sig) => !existingAlertIds.has(sig.id));
  for (const sig of alerts) rememberDismissedTradeSpike(sig.id);
  useTerminalStore.setState({
    tradeSpikeSignals: log,
    tradeSpikeAlerts: [...alerts.reverse().map((signal) => ({ signal, seenAt: now })), ...state.tradeSpikeAlerts].slice(0, 3),
  });
  try { localStorage.setItem(LOG_KEY, JSON.stringify(log)); } catch {}
  if (alerts.length && state.tradeSpikeSound) {
    playBosSignalChime("confirm", alerts[0].side === "long" ? "buy" : "sell", true);
  }
}

export function monitorTradeSpikes() {
  hydrateLog();
  const lifecycle = new AbortController();
  const startedAt = Math.floor(Date.now() / 1000);
  const catalog = new Set([...CORE, ...SYMBOLS].filter((sym) => !isFxSym(sym)));
  const markets = new Map<string, MarketScan>();
  let inFlight = 0;

  const addMarket = (sym: string) => {
    markets.set(sym, { status: "pending", dueAt: 0, lastCheckedAt: 0, position: markets.size, failures: 0, inFlight: false, watches: [], kissWatches: [] });
  };
  for (const sym of catalog) addMarket(sym);

  const publish = () => {
    const coverage: TradeSpikeCoverage = { total: markets.size, ready: 0, pending: 0, delayed: 0, unavailable: 0 };
    const watches: MarketScan["watches"] = [];
    const kissWatches: (ActiveBosWatch & { sym: string })[] = [];
    for (const market of markets.values()) {
      coverage[market.status]++;
      if (market.status === "ready") {
        watches.push(...market.watches);
        kissWatches.push(...market.kissWatches);
      }
    }
    watches.sort((a, b) => b.spikeAt - a.spikeAt || b.liquidationUsd - a.liquidationUsd);
    kissWatches.sort((a, b) => (a.grade === "A+" ? -1 : 1) - (b.grade === "A+" ? -1 : 1) || (a.barsRemaining - b.barsRemaining));
    useTerminalStore.setState({ tradeSpikeCoverage: coverage, tradeSpikeWatches: watches, liveKissWatches: kissWatches });
  };

  const poll = async (sym: string, market: MarketScan, now: number) => {
    inFlight++;
    market.inFlight = true;
    try {
      const bridged = await probeAndDetectClientBridge();
      if (bridged) {
        await waitInitialBridgeIfActive();
        if (["SPY", "QQQ", "IWM", "GDX", "IBIT"].includes(sym)) {
          market.status = "unavailable";
          market.dueAt = now + 3600;
          publish();
          return;
        }
      }
      const workspaceFeed = readFreshWorkspaceFeed(sym, now);
      let feed: ChartFeed<LiquidationCandle>;
      let trend: PriceCandle[];
      if (workspaceFeed && market.trend && market.trend.expiresAt > now) {
        feed = workspaceFeed;
        trend = market.trend.candles;
      } else {
        if (bridged) await ensureSpikeFeedBridged(sym);
        const reqSignal = AbortSignal.any([lifecycle.signal, AbortSignal.timeout(45_000)]);
        feed = await fetchSpikeFeed(sym, reqSignal);
        trend = cacheTrend(market, feed.trendCandles || [], feed.generatedAt, now);
      }
      if (lifecycle.signal.aborted) return;
      const checkedAt = Math.floor(Date.now() / 1000);
      market.lastCheckedAt = checkedAt;
      const result = scanLiquidationSpikeSignals(sym, feed.candles, trend, Math.min(feed.generatedAt, checkedAt));
      const kissRes = scanKissRejectLive(sym, feed.candles, trend, Math.min(feed.generatedAt, checkedAt));
      const expectedClose = Math.floor(checkedAt / SPIKE_BAR_SECONDS) * SPIKE_BAR_SECONDS;
      const delay = result.lastClosedAt == null ? Infinity : expectedClose - result.lastClosedAt;
      const hasMatureHistory = trend.length >= TREND_EMA_PERIOD && result.eligibleBars > 0;
      const ready = hasMatureHistory && result.trendReady && delay === 0;
      market.status = ready ? "ready" : hasMatureHistory ? "delayed" : "unavailable";
      market.watches = ready ? result.watches : [];
      market.kissWatches = hasMatureHistory ? kissRes.watches : [];
      market.failures = 0;
      const nearClose = checkedAt - expectedClose < 120;
      market.dueAt = !hasMatureHistory
        ? checkedAt + 1800
        : !ready && nearClose && delay <= SPIKE_BAR_SECONDS
          ? checkedAt + 30
          : nextTradeSpikePoll(checkedAt, market.position);
      updateLog(result.signals, startedAt, checkedAt, ready);
      if (kissRes.signals.length) {
        const curKiss = useTerminalStore.getState().liveKissSignals;
        const map = new Map<string, FpSignal & { sym: string }>();
        for (const item of curKiss) map.set(`${item.sym}:${item.signalTf || "1h"}:${item.causalConfirmTs ?? item.ts}`, item);
        let addedFresh = false;
        let newestFresh: (FpSignal & { sym: string }) | null = null;
        for (const item of kissRes.signals) {
          const k = `${item.sym}:${item.signalTf || "1h"}:${item.causalConfirmTs ?? item.ts}`;
          if (!map.has(k) && (item.causalConfirmTs ?? item.ts) >= startedAt - 1800) {
            addedFresh = true;
            newestFresh = item;
          }
          map.set(k, item);
        }
        const merged = [...map.values()].sort((a, b) => (b.causalConfirmTs || b.ts) - (a.causalConfirmTs || a.ts)).slice(0, KISS_LOG_LIMIT);
        useTerminalStore.setState({ liveKissSignals: merged });
        try { localStorage.setItem(KISS_LOG_KEY, JSON.stringify(merged)); } catch {}
        if (addedFresh && newestFresh && useTerminalStore.getState().tradeSpikeSound && useTerminalStore.getState().replayBarIdx < 0) {
          playBosSignalChime("confirm", newestFresh.side, true);
        }
      }
    } catch {
      if (lifecycle.signal.aborted) return;
      market.watches = [];
      market.kissWatches = [];
      market.lastCheckedAt = Math.floor(Date.now() / 1000);
      market.failures++;
      market.status = market.failures < 3 ? "delayed" : "unavailable";
      market.dueAt = Math.floor(Date.now() / 1000) + Math.min(300, 30 * 2 ** (market.failures - 1));
    } finally {
      inFlight--;
      market.inFlight = false;
      if (!lifecycle.signal.aborted) publish();
    }
  };

  const pump = () => {
    if (lifecycle.signal.aborted || inFlight >= MAX_IN_FLIGHT) return;
    if (typeof document !== "undefined" && document.visibilityState === "hidden") return;
    const st = useTerminalStore.getState();
    // Yield browser HTTP/1.1 sockets while primary chart + panel waves are syncing.
    if (st.syncing) return;
    const active = st.sym;
    if (!markets.has(active) && !isFxSym(active)) {
      addMarket(active);
      publish();
    }
    const now = Math.floor(Date.now() / 1000);
    const current = markets.get(active);
    if (current && !current.inFlight && current.dueAt <= now) {
      void poll(active, current, now);
      return;
    }
    const candidate = [...markets].filter(([, market]) => !market.inFlight && market.dueAt <= now)
      .sort(([, a], [, b]) => a.dueAt - b.dueAt || a.position - b.position)[0];
    if (candidate) void poll(...candidate, now);
  };
  const unsubSym = useTerminalStore.subscribe((st, prev) => {
    if (st.sym !== prev.sym && !isFxSym(st.sym)) {
      const m = markets.get(st.sym);
      const now = Math.floor(Date.now() / 1000);
      if (!m) {
        addMarket(st.sym);
        publish();
        pump();
      } else if (!m.inFlight && (m.status === "pending" || now - m.lastCheckedAt >= 45)) {
        m.dueAt = 0;
        pump();
      }
    }
  });
  publish();
  pump();
  const timer = window.setInterval(pump, PUMP_MS);
  document.addEventListener("visibilitychange", pump);
  const unlockSound = () => {
    if (useTerminalStore.getState().tradeSpikeSound) ensureAudioCtx();
  };
  window.addEventListener("pointerdown", unlockSound, { once: true });
  return () => {
    lifecycle.abort();
    unsubSym();
    window.clearInterval(timer);
    document.removeEventListener("visibilitychange", pump);
    window.removeEventListener("pointerdown", unlockSound);
  };
}
