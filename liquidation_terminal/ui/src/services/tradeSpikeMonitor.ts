import { readDismissedTradeSpikes, rememberDismissedTradeSpike, useTerminalStore } from "../store/terminalStore";
import { ActiveBosWatch, FpSignal, isZ2EligibleCryptoSym, RADAR_PACK_OPTIONS, SYMBOLS } from "../types/terminal";
import {
  isZ2AllowlistedPair,
  isZ2AllowlistedSym,
  LiquidationCandle, PriceCandle, SPIKE_BAR_SECONDS, TREND_BAR_SECONDS, TREND_EMA_PERIOD, SPIKE_SOURCES,
  TRADE_LOG_STORAGE_KEY, TradeSpikeSignal, reconcileTradeAgainstCandles, scanLiquidationSpikeSignals,
  Z2_ALLOWLIST_ENABLED, Z2_ALLOWLIST_SYMS,
} from "../utils/liquidationSpikeSignal";
import { fetchTerminal, reportApiHealth } from "./terminalApi";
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
  blockedWatches: ReturnType<typeof scanLiquidationSpikeSignals>["blockedWatches"];
  kissWatches: (ActiveBosWatch & { sym: string })[];
  regime?: { allowedSide: "short" | "long" | null; ema233: number; price: number; frBps?: number | null; narrative?: string; narrativeEnabled?: boolean; narrativeReason?: string };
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
  narrativeOnly?: boolean;
  markovBidir?: boolean;
  narrative?: "SHORT" | "LONG" | "MIXED" | "NONE";
  narrativeEnabled?: boolean;
  narrativeTradeable?: boolean;
  narrativeReason?: string;
  allowSqz?: boolean;
}

const normNarrSym = (s: string) => String(s || "").trim().toUpperCase().replace(/\.[A-Z]+$/, "").replace(/USDT$/, "");

function filterSignalsByNarrative(
  signals: readonly TradeSpikeSignal[],
  cfg: ReturnType<typeof useTerminalStore.getState>["macroNarrativeConfig"],
): TradeSpikeSignal[] {
  if (!cfg) return [...signals];
  const narrOnly = cfg.mode === "NARRATIVE_JSON_Z2_BOS_ONLY";
  const markovBidir = Boolean(cfg.markov_bidir);
  const allowSqz = Boolean(cfg.allow_sqz);
  return signals.filter((sig) => {
    const entry = cfg.assets?.[normNarrSym(sig.sym)];
    if (entry?.enabled === false) return false;
    if (!narrOnly) return true;
    if (!entry) return false;
    if (!allowSqz && sig.setupTag === "SQZ") return false;
    if (markovBidir) return true;
    const nav = String(entry.narrative || "MIXED").toUpperCase();
    if (nav !== "SHORT" && nav !== "LONG") return false;
    return sig.side === nav.toLowerCase();
  });
}

let loadedLog = false;

function hydrateLog() {
  if (loadedLog) return;
  loadedLog = true;
  try {
    localStorage.removeItem("liquidationSpikeTradeLog.v12");
    localStorage.removeItem("liquidationSpikeTradeLog.v13");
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
    const filtered = filterSignalsByNarrative(rows, useTerminalStore.getState().macroNarrativeConfig);
    useTerminalStore.setState({ tradeSpikeSignals: filtered.slice(0, TRADE_LOG_LIMIT) });
  } catch {}
}

async function fetchSpikeFeed(sym: string, signal: AbortSignal): Promise<ChartFeed<LiquidationCandle>> {
  const activeSym = normNarrSym(useTerminalStore.getState().sym);
  const reportHealth = !activeSym || normNarrSym(sym) === activeSym;
  const response = await fetchTerminal(`/api/liq/spike-feed?sym=${encodeURIComponent(sym)}`, { signal }, 35_000, reportHealth);
  if (!response.ok) throw new Error(`Spike feed error ${response.status}`);
  const feed = await response.json();
  if (!feed.ok || feed.stale || !Array.isArray(feed.candles) || !feed.candles.length ||
      !Array.isArray(feed.trendCandles) || !Number.isFinite(feed.generatedAt)) {
    throw new Error("Spike feed unavailable");
  }
  return feed;
}

function cacheTrend(market: MarketScan, rawTrend: readonly PriceCandle[], generatedAt: number, now: number) {
  const candles = rawTrend.filter((bar) => bar.isClosed !== false && bar.time + TREND_BAR_SECONDS <= generatedAt)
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
    syncZ2SignalsToBackend(signals);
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
  if (state.liveEngine?.z2SignalWriter === "backend") return;
  const cfg = state.macroNarrativeConfig;
  const scopedSignals = filterSignalsByNarrative(signals, cfg);
  const baseExisting = filterSignalsByNarrative(state.tradeSpikeSignals, cfg);
  const dismissed = readDismissedTradeSpikes();
  const existingAlertIds = new Set(state.tradeSpikeAlerts.map((a) => a.signal.id));
  const candleCtx = sym && candles?.length
    ? { sym, candles, cutoff: cutoff ?? now, reconcile: reconcileTradeAgainstCandles }
    : undefined;
  let prunedExisting = baseExisting;
  if (candleCtx && candles && candles.length > 60) {
    const normSym = String(sym).toUpperCase().replace(/USDT$/, "");
    const winSpkStart = Number(candles[48]?.time ?? candles[0]?.time ?? 0);
    const activeKeys = new Set(
      scopedSignals.map((s) => `${s.sym}:${s.setupTag === "SQZ" ? "SQZ" : "Z2"}:${s.side}:${s.confirmBarAt}`),
    );
    prunedExisting = baseExisting.filter((prev) => {
      if (String(prev.sym || "").toUpperCase().replace(/USDT$/, "") !== normSym) return true;
      const pk = `${prev.sym}:${prev.setupTag === "SQZ" ? "SQZ" : "Z2"}:${prev.side}:${prev.confirmBarAt}`;
      if (activeKeys.has(pk)) return true;
      // If spike bar + 288-bar baseline fell inside active scan window, stale prior-epoch / disallowed rows must drop
      if (Number(prev.spikeAt || 0) >= winSpkStart && Number(prev.confirmBarAt || 0) <= candleCtx.cutoff) {
        return false;
      }
      return true;
    });
  }
  const { log, fresh } = mergeTradeSpikeSignals(prunedExisting, scopedSignals, startedAt, now, dismissed, candleCtx);
  const finalLog = filterSignalsByNarrative(log, cfg);
  if (finalLog.length === state.tradeSpikeSignals.length && finalLog.every((x, i) => x === state.tradeSpikeSignals[i])) return;
  const alerts = (allowAlert && state.replayBarIdx < 0 ? fresh : [])
    .filter((sig) => !existingAlertIds.has(sig.id));
  for (const sig of alerts) rememberDismissedTradeSpike(sig.id);
  useTerminalStore.setState({
    tradeSpikeSignals: finalLog,
    tradeSpikeAlerts: [...alerts.reverse().map((signal) => ({ signal, seenAt: now })), ...state.tradeSpikeAlerts].slice(0, 3),
  });
  try { localStorage.setItem(LOG_KEY, JSON.stringify(finalLog)); } catch {}
  scheduleBackendZ2Sync(finalLog);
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
    markets.set(sym, { status: "pending", dueAt: 0, lastCheckedAt: 0, position: markets.size, failures: 0, inFlight: false, watches: [], blockedWatches: [], kissWatches: [] });
  };
  for (const sym of catalog) addMarket(sym);

  const publish = () => {
    const coverage: TradeSpikeCoverage = { total: markets.size, ready: 0, pending: 0, delayed: 0, unavailable: 0 };
    const watches: MarketScan["watches"] = [];
    const blockedWatches: MarketScan["blockedWatches"] = [];
    const kissWatches: (ActiveBosWatch & { sym: string })[] = [];
    const regimeMap: Record<string, { allowedSide: "short" | "long" | null; ema233: number; price: number; frBps?: number | null; narrative?: string; narrativeEnabled?: boolean; narrativeReason?: string }> = {};
    for (const [mktSym, market] of markets.entries()) {
      coverage[market.status]++;
      if (market.regime) regimeMap[mktSym] = market.regime;
      if (market.status === "ready" || (market.status === "delayed" && market.watches.length > 0)) {
        watches.push(...market.watches);
        kissWatches.push(...market.kissWatches);
      }
      if (market.status === "ready" || market.status === "delayed") {
        blockedWatches.push(...market.blockedWatches);
      }
    }
    watches.sort((a, b) => b.spikeAt - a.spikeAt || b.liquidationUsd - a.liquidationUsd);
    blockedWatches.sort((a, b) => b.spikeAt - a.spikeAt);
    kissWatches.sort((a, b) => (a.grade === "A+" ? -1 : 1) - (b.grade === "A+" ? -1 : 1) || (a.barsRemaining - b.barsRemaining));
    const sel = useTerminalStore.getState().selectedTradeWatch;
    const patch: Record<string, any> = {
      tradeSpikeCoverage: coverage,
      tradeSpikeWatches: watches,
      tradeSpikeBlockedWatches: blockedWatches,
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
      const storeCfg = useTerminalStore.getState().macroNarrativeConfig;
      const narrMode = Boolean(feed.narrativeOnly || storeCfg?.mode === "NARRATIVE_JSON_Z2_BOS_ONLY");
      const markovBidir = Boolean(feed.markovBidir ?? storeCfg?.markov_bidir);
      const cfgEntry = storeCfg?.assets?.[normNarrSym(sym)];
      const effNarr = (feed.narrative ?? cfgEntry?.narrative ?? (narrMode ? "NONE" : undefined)) as "SHORT" | "LONG" | "MIXED" | "NONE" | undefined;
      const effEnabled = cfgEntry?.enabled !== undefined ? Boolean(cfgEntry.enabled) : (feed.narrativeEnabled !== undefined ? Boolean(feed.narrativeEnabled) : true);
      const effAllowSqz = feed.allowSqz !== undefined ? Boolean(feed.allowSqz) : (storeCfg ? Boolean(storeCfg.allow_sqz) : true);
      if (!effEnabled || (narrMode && (markovBidir ? effNarr === "NONE" : (effNarr !== "SHORT" && effNarr !== "LONG")))) {
        const expectedClose = Math.floor(checkedAt / SPIKE_BAR_SECONDS) * SPIKE_BAR_SECONDS;
        market.status = "ready";
        market.watches = [];
        market.kissWatches = [];
        market.failures = 0;
        market.lastClosedAt = expectedClose;
        market.regime = {
          allowedSide: null,
          ema233: 0,
          price: Number(feed.candles.at(-1)?.close || 0),
          narrative: effNarr,
          narrativeEnabled: effEnabled,
          narrativeReason: !effEnabled
            ? "Paused: Liq BOS switch OFF"
            : (feed.narrativeReason ?? cfgEntry?.reason ?? "Filtered: MIXED / not in narrative JSON"),
        };
        market.dueAt = checkedAt + 120;
        updateLog([], startedAt, checkedAt, false, sym, feed.candles, Math.min(feed.generatedAt, checkedAt));
        return;
      }
      const state = useTerminalStore.getState();
      const liqSpec = resolveLiqZConfig(state.liveEngine?.z2SignalWriter === "backend" ? "w288_unwin" : state.liqZMode);
      const result = scanLiquidationSpikeSignals(
        sym,
        feed.candles,
        trend,
        Math.min(feed.generatedAt, checkedAt),
        liqSpec,
        undefined,
        narrMode ? { narrativeBias: effNarr, allowSqz: effAllowSqz, markovBidir } : undefined,
      );
      const expectedClose = Math.floor(checkedAt / SPIKE_BAR_SECONDS) * SPIKE_BAR_SECONDS;
      const delay = result.lastClosedAt == null ? Infinity : expectedClose - result.lastClosedAt;
      const hasMatureHistory = (narrMode && !markovBidir) ? result.eligibleBars > 0 : (trend.length >= TREND_EMA_PERIOD && result.eligibleBars > 0);
      const ready = hasMatureHistory && result.trendReady && delay === 0;
      const keepPrimaryWatches = Boolean(
        feed.klineFallback &&
        !market.lastWasFallback &&
        market.status === "ready" &&
        market.lastClosedAt === result.lastClosedAt,
      );
      const keepDelayedWatches = hasMatureHistory && result.trendReady && delay > 0 && delay <= 2 * SPIKE_BAR_SECONDS;
      if (!keepPrimaryWatches) {
        market.status = ready ? "ready" : hasMatureHistory ? "delayed" : "unavailable";
        market.watches = (ready || keepDelayedWatches) ? result.watches : [];
        market.blockedWatches = (ready || keepDelayedWatches) ? result.blockedWatches : [];
        market.regime = result.allowedSide
          ? {
              allowedSide: result.allowedSide,
              ema233: result.latestEma233,
              price: result.latestPrice,
              frBps: result.latestFrBps,
              ...(narrMode
                ? { narrative: effNarr, narrativeEnabled: effEnabled, narrativeReason: feed.narrativeReason ?? cfgEntry?.reason, markovBidir, markovState: result.markovState }
                : { narrativeEnabled: effEnabled }),
            }
          : undefined;
        market.lastClosedAt = result.lastClosedAt ?? undefined;
        market.lastWasFallback = Boolean(feed.klineFallback);
      }
      market.kissWatches = [];
      market.failures = 0;
      const nearClose = checkedAt - expectedClose < 120;
      const hasWatch = market.watches.length > 0;
      market.dueAt = feed.klineFallback
        ? checkedAt + 20
        : !hasMatureHistory
          ? checkedAt + 1800
          : !ready && nearClose && delay <= SPIKE_BAR_SECONDS
            ? checkedAt + (hasWatch ? 15 : 30)
            : nextTradeSpikePoll(checkedAt, market.position, hasWatch);
      if (!keepPrimaryWatches) {
        updateLog(result.signals, startedAt, checkedAt, ready, sym, feed.candles, Math.min(feed.generatedAt, checkedAt));
      }
    } catch {
      if (lifecycle.signal.aborted) return;
      market.watches = [];
      market.blockedWatches = [];
      market.kissWatches = [];
      market.lastCheckedAt = Math.floor(Date.now() / 1000);
      market.failures++;
      market.status = market.failures < 3 ? "delayed" : "unavailable";
      market.dueAt = Math.floor(Date.now() / 1000) + (market.failures === 1 ? 8 : Math.min(300, 30 * 2 ** (market.failures - 2)));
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
    const cfg = st.macroNarrativeConfig;
    const cfgOnly = Boolean(cfg?.mode === "NARRATIVE_JSON_Z2_BOS_ONLY" && cfg.assets && Object.keys(cfg.assets).length > 0);
    const active = st.sym;
    if (cfgOnly) {
      const cfgSyms = new Set(Object.keys(cfg!.assets));
      if (!cfgSyms.has(normNarrSym(active))) {
        // Keep active chart symbol's regime status updated even if excluded
      }
      for (const k of [...markets.keys()]) {
        if (!cfgSyms.has(normNarrSym(k)) && k !== active) markets.delete(k);
      }
      for (const cs of cfgSyms) {
        if (!markets.has(cs)) addMarket(cs);
      }
    } else if (!markets.has(active) && (Z2_ALLOWLIST_ENABLED ? isZ2AllowlistedSym(active) : isZ2EligibleCryptoSym(active))) {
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
      .sort(([, a], [, b]) => (b.watches.length > 0 ? 1 : 0) - (a.watches.length > 0 ? 1 : 0) || a.dueAt - b.dueAt || a.position - b.position)[0];
    if (candidate) void poll(...candidate, now);
    if (inFlight < MAX_IN_FLIGHT) {
      const hasPending = [...markets.values()].some((m) => !m.inFlight && m.dueAt <= now && m.status === "pending");
      if (hasPending) window.setTimeout(pump, FAST_PUMP_MS);
    }
  };
  const unsubSym = useTerminalStore.subscribe((st, prev) => {
    if (st.macroNarrativeConfig !== prev.macroNarrativeConfig && st.macroNarrativeConfig) {
      const nextCfg = st.macroNarrativeConfig;
      const nextLog = filterSignalsByNarrative(st.tradeSpikeSignals, nextCfg);
      if (nextLog.length !== st.tradeSpikeSignals.length) {
        useTerminalStore.setState({ tradeSpikeSignals: nextLog });
        try { localStorage.setItem(LOG_KEY, JSON.stringify(nextLog)); } catch {}
      }
      const markovBidirCfg = Boolean(nextCfg.markov_bidir);
      for (const [k, m] of markets.entries()) {
        const entry = nextCfg.assets?.[normNarrSym(k)];
        const nav = entry?.narrative;
        const isOff = entry?.enabled === false || (nextCfg.mode === "NARRATIVE_JSON_Z2_BOS_ONLY" && !markovBidirCfg && nav !== "SHORT" && nav !== "LONG");
        if (isOff) {
          m.watches = [];
          m.kissWatches = [];
          if (m.regime) {
            m.regime = { ...m.regime, allowedSide: null, narrativeEnabled: entry?.enabled !== false };
          }
        }
        m.dueAt = 0;
      }
      publish();
      pump();
      return;
    }
    if (st.liqZMode !== prev.liqZMode && st.liveEngine?.z2SignalWriter !== "backend") {
      for (const m of markets.values()) {
        m.dueAt = 0;
        m.watches = [];
      }
      useTerminalStore.setState({ tradeSpikeWatches: [], tradeSpikeSignals: [] });
      try { localStorage.removeItem(LOG_KEY); } catch {}
      pump();
      return;
    }
    if (st.sym !== prev.sym) {
      reportApiHealth("/api/liq/spike-feed");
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
  const syncNarrativeConfig = async () => {
    try {
      const resp = await fetchTerminal("/api/liq/narrative-config", { signal: AbortSignal.any([lifecycle.signal, AbortSignal.timeout(10_000)]) });
      if (!resp.ok) return;
      const jsonCfg = await resp.json();
      if (!jsonCfg || typeof jsonCfg !== "object" || !jsonCfg.ok) return;
      const prevCfg = useTerminalStore.getState().macroNarrativeConfig;
      const changed = prevCfg?.updated_at_utc !== jsonCfg.updated_at_utc || JSON.stringify(prevCfg?.assets) !== JSON.stringify(jsonCfg.assets);
      const nextLog = filterSignalsByNarrative(useTerminalStore.getState().tradeSpikeSignals, jsonCfg);
      useTerminalStore.setState({ macroNarrativeConfig: jsonCfg, tradeSpikeSignals: nextLog });
      try { localStorage.setItem(LOG_KEY, JSON.stringify(nextLog)); } catch {}
      if (changed) {
        for (const [k, m] of markets.entries()) {
          const entry = jsonCfg.assets?.[normNarrSym(k)];
          const nav = entry?.narrative;
          if (entry?.enabled === false || (nav !== "SHORT" && nav !== "LONG")) m.watches = [];
          m.dueAt = 0;
        }
        publish();
        pump();
      }
    } catch {}
  };
  void syncNarrativeConfig();
  const narrTimer = window.setInterval(() => void syncNarrativeConfig(), 60_000);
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
    window.clearInterval(narrTimer);
    document.removeEventListener("visibilitychange", pump);
    window.removeEventListener("pointerdown", unlockSound);
  };
}
