import { readDismissedTradeSpikes, rememberDismissedTradeSpike, useTerminalStore } from "../store/terminalStore";
import { ActiveBosWatch, FpSignal, isZ2EligibleCryptoSym, RADAR_PACK_OPTIONS, SYMBOLS } from "../types/terminal";
import {
  isZ2AllowlistedPair,
  isZ2AllowlistedSym,
  LiquidationCandle, PriceCandle, SPIKE_BAR_SECONDS, TREND_BAR_SECONDS, TREND_EMA_PERIOD, SPIKE_SOURCES,
  TRADE_LOG_STORAGE_KEY, TradeSpikeSignal, reconcileTradeAgainstCandles, scanLiquidationSpikeSignals,
  Z2_ALLOWLIST_ENABLED, Z2_ALLOWLIST_SYMS,
} from "../utils/liquidationSpikeSignal";
import { fetchTerminal } from "./terminalApi";
import { syncZ2SignalsToBackend } from "./wsManager";
import { ensureSpikeFeedBridged, probeAndDetectClientBridge, waitInitialBridgeIfActive } from "./clientLiveBridge";
import { ensureAudioCtx, playBosSignalChime } from "./audioAlerts";
import { mergeTradeSpikeSignals, nextTradeSpikePoll, TRADE_LOG_LIMIT, TradeSpikeCoverage } from "../utils/tradeSpikeFeed";
import { resolveLiqZConfig } from "../utils/liqZScore";

const LOG_KEY = TRADE_LOG_STORAGE_KEY;
const PUMP_MS = 650;
const FAST_PUMP_MS = 180;
const MAX_IN_FLIGHT = 3;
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
  regime?: { allowedSide: "short" | "long"; ema233: number; price: number; frBps?: number | null };
  trend?: { candles: PriceCandle[]; expiresAt: number };
  lastClosedAt?: number;
  lastWasFallback?: boolean;
}

interface ChartFeed<Candle> {
  candles: Candle[];
  generatedAt: number;
  trendCandles?: PriceCandle[];
  klineFallback?: boolean;
  klineVenue?: string;
}

let loadedLog = false;

function hydrateLog() {
  if (loadedLog) return;
  loadedLog = true;
  try {
    localStorage.removeItem("liquidationSpikeTradeLog.v9");
    const saved = JSON.parse(localStorage.getItem(LOG_KEY) || "[]");
    if (!Array.isArray(saved)) return;
    const rows = saved.filter((item) => typeof item?.id === "string" && typeof item.sym === "string" &&
      isZ2EligibleCryptoSym(item.sym) &&
      (item.side === "short" || item.side === "long") &&
      (!Z2_ALLOWLIST_ENABLED || isZ2AllowlistedPair(item.sym, item.side)) &&
      (!item.liqSide || item.liqSide === item.side) &&
      Number.isFinite(item.confirmedAt) &&
      Number.isFinite(item.sl) && Number.isFinite(item.tp2r) &&
      Object.hasOwn(SPIKE_SOURCES, item.source));
    useTerminalStore.setState({ tradeSpikeSignals: rows.slice(0, TRADE_LOG_LIMIT) });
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
  return !d?.stale && !d?.sources?.klineFallback && d?.sym === sym && d.tf === "30m" && d.window === "14d" && d.model === 1 && d.mode === "coin" &&
    Array.isArray(d.candles) && d.candles.length > 0 && now - d.generatedAt <= 10 ? d : null;
}

let z2SyncTimer = 0;
function scheduleBackendZ2Sync(signals: TradeSpikeSignal[]) {
  if (!signals.length) return;
  if (z2SyncTimer) window.clearTimeout(z2SyncTimer);
  z2SyncTimer = window.setTimeout(() => {
    z2SyncTimer = 0;
    const latest = useTerminalStore.getState().tradeSpikeSignals;
    if (latest.length) void syncZ2SignalsToBackend(latest);
  }, 1200);
}

function updateLog(
  signals: TradeSpikeSignal[],
  startedAt: number,
  now: number,
  allowAlert: boolean,
  sym?: string,
  candles?: readonly LiquidationCandle[],
  cutoff?: number,
) {
  const state = useTerminalStore.getState();
  const dismissed = readDismissedTradeSpikes();
  const existingAlertIds = new Set(state.tradeSpikeAlerts.map((a) => a.signal.id));
  const candleCtx = sym && candles?.length
    ? { sym, candles, cutoff: cutoff ?? now, reconcile: reconcileTradeAgainstCandles }
    : undefined;
  const { log, fresh } = mergeTradeSpikeSignals(state.tradeSpikeSignals, signals, startedAt, now, dismissed, candleCtx);
  if (log === state.tradeSpikeSignals) return;
  const alerts = (allowAlert && state.replayBarIdx < 0 ? fresh : [])
    .filter((sig) => !existingAlertIds.has(sig.id));
  for (const sig of alerts) rememberDismissedTradeSpike(sig.id);
  useTerminalStore.setState({
    tradeSpikeSignals: log,
    tradeSpikeAlerts: [...alerts.reverse().map((signal) => ({ signal, seenAt: now })), ...state.tradeSpikeAlerts].slice(0, 3),
  });
  try { localStorage.setItem(LOG_KEY, JSON.stringify(log)); } catch {}
  scheduleBackendZ2Sync(log);
  if (alerts.length && state.tradeSpikeSound) {
    playBosSignalChime("confirm", alerts[0].side === "long" ? "buy" : "sell", true);
  }
}

export function monitorTradeSpikes() {
  hydrateLog();
  const lifecycle = new AbortController();
  const startedAt = Math.floor(Date.now() / 1000);
  const baseCatalog = Z2_ALLOWLIST_ENABLED ? Z2_ALLOWLIST_SYMS : [...CORE, ...SYMBOLS];
  const catalog = new Set(baseCatalog.filter((sym) => isZ2EligibleCryptoSym(sym)));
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
    const regimeMap: Record<string, { allowedSide: "short" | "long"; ema233: number; price: number; frBps?: number | null }> = {};
    for (const [mktSym, market] of markets.entries()) {
      coverage[market.status]++;
      if (market.regime) regimeMap[mktSym] = market.regime;
      if (market.status === "ready") {
        watches.push(...market.watches);
        kissWatches.push(...market.kissWatches);
      }
    }
    watches.sort((a, b) => b.spikeAt - a.spikeAt || b.liquidationUsd - a.liquidationUsd);
    kissWatches.sort((a, b) => (a.grade === "A+" ? -1 : 1) - (b.grade === "A+" ? -1 : 1) || (a.barsRemaining - b.barsRemaining));
    const sel = useTerminalStore.getState().selectedTradeWatch;
    const patch: Record<string, any> = {
      tradeSpikeCoverage: coverage,
      tradeSpikeWatches: watches,
      tradeSpikeRegime: regimeMap,
      liveKissWatches: kissWatches,
    };
    if (sel && markets.get(sel.sym)?.status === "ready") {
      const exact = watches.find((w) => w.sym === sel.sym && w.side === sel.side && w.spikeAt === sel.spikeAt);
      if (!exact) {
        patch.selectedTradeWatch = watches.find((w) => w.sym === sel.sym && w.side === sel.side) ?? null;
      }
    }
    useTerminalStore.setState(patch);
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
      const liqSpec = resolveLiqZConfig(useTerminalStore.getState().liqZMode);
      const result = scanLiquidationSpikeSignals(sym, feed.candles, trend, Math.min(feed.generatedAt, checkedAt), liqSpec);
      const expectedClose = Math.floor(checkedAt / SPIKE_BAR_SECONDS) * SPIKE_BAR_SECONDS;
      const delay = result.lastClosedAt == null ? Infinity : expectedClose - result.lastClosedAt;
      const hasMatureHistory = trend.length >= TREND_EMA_PERIOD && result.eligibleBars > 0;
      const ready = hasMatureHistory && result.trendReady && delay === 0;
      const keepPrimaryWatches = Boolean(
        feed.klineFallback &&
        !market.lastWasFallback &&
        market.status === "ready" &&
        market.lastClosedAt === result.lastClosedAt,
      );
      if (!keepPrimaryWatches) {
        market.status = ready ? "ready" : hasMatureHistory ? "delayed" : "unavailable";
        market.watches = ready ? result.watches : [];
        market.regime = result.allowedSide && result.latestEma233 > 0
          ? { allowedSide: result.allowedSide, ema233: result.latestEma233, price: result.latestPrice, frBps: result.latestFrBps }
          : undefined;
        market.lastClosedAt = result.lastClosedAt ?? undefined;
        market.lastWasFallback = Boolean(feed.klineFallback);
      }
      market.kissWatches = [];
      market.failures = 0;
      const nearClose = checkedAt - expectedClose < 120;
      market.dueAt = feed.klineFallback
        ? checkedAt + 20
        : !hasMatureHistory
          ? checkedAt + 1800
          : !ready && nearClose && delay <= SPIKE_BAR_SECONDS
            ? checkedAt + 30
            : nextTradeSpikePoll(checkedAt, market.position);
      if (!keepPrimaryWatches) {
        updateLog(result.signals, startedAt, checkedAt, ready, sym, feed.candles, Math.min(feed.generatedAt, checkedAt));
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
    if (!markets.has(active) && (Z2_ALLOWLIST_ENABLED ? isZ2AllowlistedSym(active) : isZ2EligibleCryptoSym(active))) {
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
    if (inFlight < MAX_IN_FLIGHT) {
      const hasPending = [...markets.values()].some((m) => !m.inFlight && m.dueAt <= now && m.status === "pending");
      if (hasPending) window.setTimeout(pump, FAST_PUMP_MS);
    }
  };
  const unsubSym = useTerminalStore.subscribe((st, prev) => {
    if (st.liqZMode !== prev.liqZMode) {
      for (const m of markets.values()) {
        m.dueAt = 0;
        m.watches = [];
      }
      useTerminalStore.setState({ tradeSpikeWatches: [], tradeSpikeSignals: [] });
      try { localStorage.removeItem(LOG_KEY); } catch {}
      pump();
      return;
    }
    if (st.sym !== prev.sym && (Z2_ALLOWLIST_ENABLED ? isZ2AllowlistedSym(st.sym) : isZ2EligibleCryptoSym(st.sym))) {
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
  const existingLog = useTerminalStore.getState().tradeSpikeSignals;
  if (existingLog.length) scheduleBackendZ2Sync(existingLog);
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
