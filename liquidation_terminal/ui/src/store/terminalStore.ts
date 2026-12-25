import { create } from "zustand";
import {
  ActiveBosWatch,
  BosRadarPayload,
  DeepTradeEvent,
  DomSnapshot,
  FpBarEntry,
  FpClusterMode,
  FpSignal,
  FpTickMult,
  GexPayload,
  HighlightedLevel,
  HitLevelRecord,
  HitToast,
  IcebergOrderEvent,
  isFxSym,
  LadderPreview,
  LaddersPayload,
  LiqTapeEvent,
  normalizeSym,
  QuantTelemetryPayload,
  StrategySleevesPayload,
  SweepRadarPack,
  SweepRadarPayload,
  SweepTimingPayload,
  WhalesPayload,
  WhaleBookmapPayload,
  EntityFlowPayload,
} from "../types/terminal";
import { fmtPx, fmtUsd, makeLevelKey } from "../utils/formatters";
import { resolveLayoutDefault, sanitizeLayoutSnapshot } from "../utils/layoutSanitizer";
import { playBigLiqChime } from "../services/audioAlerts";
import type { BlockedWatchMarker, LiquidationSpike, TradeSpikeSignal } from "../utils/liquidationSpikeSignal";
import type { LiqZMode } from "../utils/liqZScore";
import type { BubbleScaleMode } from "../utils/tradeBubbles";
import type { TradeSpikeCoverage } from "../utils/tradeSpikeFeed";

const DISMISSED_SPIKE_KEY = "liquidationSpikeDismissed.v1";

// Persisted layout / settings snapshot — saved via the "Save layout" button in
// Settings, restored on startup so a tuned workspace survives reloads.
const LAYOUT_KEY = "terminalLayout.v1";
const STRATEGY_MUTES_KEY = "strategyMutes.v1";

export interface LayoutSnapshot {
  sym: string;
  tf: string;
  win: string;
  model: number;
  mode: "coin" | "pair";
  lens: "both" | "walls" | "heat" | "bands";
  sensitivity: "low" | "med" | "high";
  heatPalette: "legend" | "deepcharts" | "neon" | "classic";
  chartTheme: "obsidian" | "legend" | "emerald";
  chartLabels: "compact" | "detailed";
  chartType: "candles" | "footprint" | "fp_liq" | "bookmap";
  fpClusterMode: FpClusterMode;
  fpTickMult: FpTickMult;
  fpShowVa: boolean;
  fpShowImb: boolean;
  fpShowFooterStats: boolean;
  subMode: "all" | "liqs" | "wt" | "oicvd" | "off";
  showProfile: boolean;
  showKeyLevels: boolean;
  showSignals: boolean;
  showIcebergs: boolean;
  showWhaleOrders: boolean;
  showSweepTimers: boolean;
  showVwap: boolean;
  showGex: boolean;
  showEmaRibbon: boolean;
  showFpDrawer: boolean;
  zenMode: boolean;
  showTradeBubbles: boolean;
  bubbleScaleMode: BubbleScaleMode;
  bubbleMinUsd: number;
}

function readLayout(): Partial<LayoutSnapshot> {
  try {
    return sanitizeLayoutSnapshot<LayoutSnapshot>(JSON.parse(localStorage.getItem(LAYOUT_KEY) || "{}"));
  } catch {
    return {};
  }
}

// Merge a saved layout snapshot over the defaults so a tuned workspace restores safely.
const _savedLayout = typeof localStorage !== "undefined" ? readLayout() : {};
function layoutDefault<T>(def: T, key: keyof LayoutSnapshot): T {
  return resolveLayoutDefault<T, LayoutSnapshot>(def, key, _savedLayout);
}

export function readDismissedTradeSpikes(): Set<string> {
  try {
    const raw = JSON.parse(localStorage.getItem(DISMISSED_SPIKE_KEY) || "[]");
    return new Set(Array.isArray(raw) ? raw.filter((x) => typeof x === "string") : []);
  } catch {
    return new Set();
  }
}

export function rememberDismissedTradeSpike(id: string): void {
  try {
    const existing = [...readDismissedTradeSpikes()].filter((x) => x !== id);
    existing.unshift(id);
    localStorage.setItem(DISMISSED_SPIKE_KEY, JSON.stringify(existing.slice(0, 250)));
  } catch {}
}

export type VenueFilter = "all" | "binance" | "okx" | "bybit" | "gate" | "kraken" | "hyperliquid";

export interface LadderViewRow {
  price: number;
  bid: number;
  ask: number;
  delta: number;
  total: number;
  buyImb?: boolean;
  sellImb?: boolean;
  inVa?: boolean;
}

export interface LadderViewState {
  modeLbl: string;
  subtitle: string;
  finNote: string | null;
  pocPrice?: number | null;
  vah?: number | null;
  val?: number | null;
  rows: LadderViewRow[];
}

export interface MacroNarrativeAssetEntry {
  narrative: "SHORT" | "LONG" | "MIXED";
  group?: string;
  enabled?: boolean;
  tradeable?: boolean;
  reason?: string;
  next_catalyst?: string;
  updated_at_utc?: string;
  toggle_updated_at_utc?: string;
}

export interface MacroNarrativeConfig {
  ok: boolean;
  mode: string;
  skip_mixed?: boolean;
  markov_bidir?: boolean;
  allow_sqz?: boolean;
  updated_at_utc?: string;
  last_check_utc?: string;
  regime_summary?: string;
  latest_ff_headlines?: string[];
  disabled_assets?: string[];
  assets: Record<string, MacroNarrativeAssetEntry>;
}

export interface TerminalState {
  sym: string;
  tf: string;
  win: string;
  model: number;
  mode: "coin" | "pair";
  lens: "both" | "walls" | "heat" | "bands";
  sensitivity: "low" | "med" | "high";
  heatPalette: "legend" | "deepcharts" | "neon" | "classic";
  chartTheme: "obsidian" | "legend" | "emerald";
  chartLabels: "compact" | "detailed";
  chartType: "candles" | "footprint" | "fp_liq" | "bookmap";
  fpClusterMode: FpClusterMode;
  fpTickMult: FpTickMult;
  fpImbRatio: number;
  fpShowVa: boolean;
  fpShowImb: boolean;
  fpShowFooterStats: boolean;
  subMode: "all" | "liqs" | "wt" | "oicvd" | "off";

  showProfile: boolean;
  showKeyLevels: boolean;
  showSignals: boolean;
  showIcebergs: boolean;
  showWhaleOrders: boolean;
  showSweepTimers: boolean;
  showVwap: boolean;
  showGex: boolean;
  showEmaRibbon: boolean;
  showFpDrawer: boolean;
  zenMode: boolean;
  showTradeBubbles: boolean;
  bubbleScaleMode: BubbleScaleMode;
  bubbleMinUsd: number;

  sideTab: "liq" | "ice" | "dom" | "whales" | "stops" | "sweep" | "trade" | "risk" | "institutions";
  liveKissWatches: (ActiveBosWatch & { sym: string })[];
  liveKissSignals: (FpSignal & { sym: string })[];
  tradeSpikeSignals: TradeSpikeSignal[];
  tradeSpikeWatches: LiquidationSpike[];
  tradeSpikeBlockedWatches: BlockedWatchMarker[];
  tradeSpikeRegime: Record<string, { allowedSide: "short" | "long" | null; ema233: number; price: number; frBps?: number | null; narrative?: string; narrativeEnabled?: boolean; narrativeReason?: string; markovBidir?: boolean; markovState?: string | null }>;
  macroNarrativeConfig: MacroNarrativeConfig | null;
  tradeSpikeCoverage: TradeSpikeCoverage;
  tradeSpikeAlerts: { signal: TradeSpikeSignal; seenAt: number }[];
  dismissTradeSpikeAlert: (id: string) => void;
  tradeSpikeSound: boolean;
  selectedTradeSpikeId: string | null;
  selectedTradeWatch: LiquidationSpike | null;
  setTradeSpikeSound: (on: boolean) => void;
  drawerOpen: boolean;
  drawerTall: boolean;
  studioTab: "signals" | "walls" | "conf" | "icebergs" | "quant" | "live" | "strats";
  mutedStrategies: Record<string, boolean>;
  toggleStrategyMuted: (key: string) => void;
  commandOpen: boolean;

  wsStatus: "CONNECTING" | "WS LIVE" | "MT5+FX LIVE" | "SPOT FALLBACK" | "STALE" | "RECONNECTING" | "REST ONLY";
  syncing: boolean;
  chartError: string | null;
  leftEdgePrompt: boolean;

  data: any;
  conf: any;
  sigData: any;
  liveEngine: any;
  dryPnlTick: {
    ts: number;
    marks: Record<string, number>;
    trades: any[];
    summary: any;
    open_positions?: any[];
    pending_orders?: any[];
    mt5_status?: any;
    z2_trades?: any[];
    z2_asset_stats?: any[];
  } | null;
  engineLastReceivedAt: number;
  engineError: string | null;
  fpData: {
    fpTick: number;
    baseFpTick?: number;
    tickMult?: number;
    fpSource: string;
    coveredBars?: number;
    formingBarTs?: number;
    lastAggId?: number;
    lastTradeTsMs?: number;
    formingIsExactAgg?: boolean;
    bars: Record<string, FpBarEntry>;
  } | null;
  liveStats: any;
  domSnapshot: DomSnapshot | null;
  gexData: GexPayload | null;
  quantData: QuantTelemetryPayload | null;
  quantLoading: boolean;
  sweepTiming: SweepTimingPayload | null;
  sweepRadar: SweepRadarPayload | null;
  sweepRadarLoading: boolean;
  bosRadar: BosRadarPayload | null;
  strategySleeves: StrategySleevesPayload | null;
  bosAlertsOn: boolean;
  sweepTimerMode: "median" | "danger";
  sweepAlertsOn: boolean;
  sweepAlertLeadMin: 15 | 30 | 60;
  sweepRadarPack: SweepRadarPack;
  liqZMode: LiqZMode;

  livePrice: number | null;
  lastCandleOpen: number | null;
  lastFundingRatePct: number | null;
  nextFundingMs: number;
  lastEma89: number | null;
  lastEma233: number | null;
  liveDelta: number;
  liveMinDelta: number;
  liveMaxDelta: number;
  liveFpTick: number;
  ladderView: LadderViewState;

  selectedWallIdx: number;
  selectedSigIdx: number;
  selectedConfKey: string | null;
  activeTierTf: string | null;
  highlightedLevels: HighlightedLevel[];
  hitLevels: Record<string, HitLevelRecord>;
  hitToasts: HitToast[];
  replayBarIdx: number;
  /** Candle index under the chart crosshair; -1 when no candle is hovered. Drives the hover Z-score. */
  hoverIdx: number;
  customHudText: string | null;

  enabledSigTypes: string[];
  sigFilter: string;
  sigSearch: string;
  wallFilter: string;
  wallSearch: string;
  liveTradeModeFilter: "ALL" | "LIVE" | "DRY";

  // Unified Global Threshold & Link Filter
  globalMinUsd: number;
  linkThresholds: boolean;
  setUnifiedThreshold: (usd: number, sourceKey?: "global" | "liq" | "ice" | "whale" | "bookmap" | "deep") => void;

  // Liquidations slice
  liqTapeRows: LiqTapeEvent[];
  liqTapeScope: "all" | "sym";
  liqTapeVenue: VenueFilter;
  liqTapeSeeded: boolean;
  bigLiqThreshUsd: number;
  soundAlertsOn: boolean;
  bigLiqBanner: { text: string; isLong: boolean } | null;
  forcePrints: string[];

  // Deep institutional aggressive prints slice
  deepTrades: DeepTradeEvent[];
  deepTradesMinUsd: number;
  deepTradesSeeded: boolean;
  bigDeepBanner: { text: string; isBuy: boolean } | null;

  // Icebergs slice
  iceEvents: IcebergOrderEvent[];
  iceVenue: VenueFilter;
  iceStatusFilter: "all" | "ACTIVE";
  iceThreshUsd: number;
  iceSoundOn: boolean;
  iceSeeded: boolean;
  bigIceBanner: { text: string; isBuy: boolean } | null;

  // Live Hyperliquid / Hyperdash + CoinGlass Multi-Venue Whale Orderbook & Bookmap slices
  whalesData: WhalesPayload | null;
  whalesLoading: boolean;
  whalesScope: "sym" | "all";
  whalesFilter: "all" | "named" | "dir" | "smart";
  whalesView: "cg_book" | "cg_history" | "orders" | "wallets" | "entity_flow";
  whalesMinUsd: number;
  customWhaleRaw: string;

  whaleBookmapData: WhaleBookmapPayload | null;
  whaleBookmapLoading: boolean;
  entityFlowData: EntityFlowPayload | null;
  entityFlowLoading: boolean;
  bookmapMinUsd: number;
  bookmapMarket: "all" | "futures" | "spot";
  bookmapExchange: string;
  bookmapBandPct: number;
  bookmapShowBids: boolean;
  bookmapShowAsks: boolean;
  bookmapShowTrades: boolean;
  bookmapShowCancelled: boolean;
  selectedBookmapWallId: string | null;

  // Hyperdash-style Liquidations & Stops Ladder slice
  laddersData: LaddersPayload | null;
  laddersLoading: boolean;
  laddersView: "stops" | "liquidations";
  laddersGranularity: "fine" | "medium" | "coarse";

  // Actions
  setSym: (sym: string) => void;
  setTf: (tf: string) => void;
  setWin: (win: string) => void;
  setModel: (model: number) => void;
  setMode: (mode: "coin" | "pair") => void;
  setLens: (lens: "both" | "walls" | "heat" | "bands") => void;
  setSens: (sens: "low" | "med" | "high") => void;
  setHeatPalette: (p: "legend" | "deepcharts" | "neon" | "classic") => void;
  setChartTheme: (t: "obsidian" | "legend" | "emerald") => void;
  setChartLabels: (labels: TerminalState["chartLabels"]) => void;
  setChartType: (ct: "candles" | "footprint" | "fp_liq" | "bookmap") => void;
  setFpClusterMode: (m: FpClusterMode) => void;
  setFpTickMult: (mult: FpTickMult) => void;
  setSubMode: (sm: "all" | "liqs" | "wt" | "oicvd" | "off") => void;
  toggleFlag: (key: "showProfile" | "showKeyLevels" | "showSignals" | "showIcebergs" | "showWhaleOrders" | "showSweepTimers" | "showVwap" | "showGex" | "showEmaRibbon" | "showFpDrawer" | "zenMode" | "fpShowVa" | "fpShowImb" | "fpShowFooterStats" | "showTradeBubbles") => void;
  setSideTab: (tab: TerminalState["sideTab"]) => void;
  setDrawer: (open: boolean, tab?: "signals" | "walls" | "conf" | "icebergs" | "quant" | "live" | "strats") => void;
  setDrawerTall: (tall: boolean) => void;
  setCommandOpen: (open: boolean) => void;
  setFilterState: (patch: Partial<TerminalState>) => void;
  saveLayout: () => void;

  toggleSigType: (t: string) => void;
  pinLevel: (key: string, price: number, side: string, label: string, usd: number, tfs: string[]) => void;
  focusIcebergLevel: (ice: IcebergOrderEvent) => void;
  clearLevelHighlights: () => void;
  dismissToast: (id: string) => void;
  evaluateLevelHits: (hi: number, lo: number, close: number, hitTs: number) => void;

  addLiqTapeEvents: (items: LiqTapeEvent[], isRealtimeWs?: boolean, forcePrintText?: string | null) => void;
  addDeepTradeEvents: (items: DeepTradeEvent[], allowAlert?: boolean) => void;
  addIcebergEvents: (items: IcebergOrderEvent[], allowAlert?: boolean) => void;
  showLadderPreview: (lad: LadderPreview, title: string, modeLbl: string, finNote: string | null) => void;
}

const _liqSeen = new Set<string>();
const _iceAlerted = new Set<string>();
const _deepAlerted = new Set<string>();

function lsGet(k: string, def: string): string {
  try {
    return typeof localStorage !== "undefined" ? (localStorage.getItem(k) ?? def) : def;
  } catch {
    return def;
  }
}

function lsSet(k: string, v: string): void {
  try {
    if (typeof localStorage !== "undefined") localStorage.setItem(k, v);
  } catch {}
}

export const useTerminalStore = create<TerminalState>((set, get) => ({
  sym: layoutDefault("BTC", "sym"),
  tf: layoutDefault("15m", "tf"),
  win: layoutDefault("7d", "win"),
  model: layoutDefault(1, "model"),
  mode: layoutDefault("coin", "mode"),
  lens: layoutDefault("both", "lens"),
  sensitivity: layoutDefault("med", "sensitivity"),
  heatPalette: layoutDefault("legend", "heatPalette"),
  chartTheme: layoutDefault(
    (["obsidian", "legend", "emerald"].includes(lsGet("chartTheme", "legend")) ? lsGet("chartTheme", "legend") : "legend") as TerminalState["chartTheme"],
    "chartTheme",
  ),
  chartLabels: layoutDefault("compact", "chartLabels"),
  chartType: layoutDefault("candles", "chartType"),
  fpClusterMode: layoutDefault("bid_ask", "fpClusterMode"),
  fpTickMult: layoutDefault(0, "fpTickMult"),
  fpImbRatio: 3.0,
  fpShowVa: layoutDefault(true, "fpShowVa"),
  fpShowImb: layoutDefault(true, "fpShowImb"),
  fpShowFooterStats: layoutDefault(true, "fpShowFooterStats"),
  subMode: layoutDefault("all", "subMode"),

  showProfile: layoutDefault(true, "showProfile"),
  showKeyLevels: layoutDefault(true, "showKeyLevels"),
  showSignals: layoutDefault(true, "showSignals"),
  showIcebergs: layoutDefault(true, "showIcebergs"),
  showWhaleOrders: layoutDefault(true, "showWhaleOrders"),
  showSweepTimers: layoutDefault(true, "showSweepTimers"),
  showVwap: layoutDefault(true, "showVwap"),
  showGex: layoutDefault(true, "showGex"),
  showEmaRibbon: layoutDefault(true, "showEmaRibbon"),
  showFpDrawer: layoutDefault(true, "showFpDrawer"),
  zenMode: layoutDefault(false, "zenMode"),
  showTradeBubbles: layoutDefault(lsGet("showTradeBubbles", "1") !== "0", "showTradeBubbles"),
  bubbleScaleMode: layoutDefault(
    (["sqrt", "linear", "log"].includes(lsGet("bubbleScaleMode", "sqrt"))
      ? lsGet("bubbleScaleMode", "sqrt")
      : "sqrt") as BubbleScaleMode,
    "bubbleScaleMode",
  ),
  bubbleMinUsd: layoutDefault(Number(lsGet("bubbleMinUsd", "0")) || 0, "bubbleMinUsd"),

  sideTab: "trade",
  liveKissWatches: [],
  liveKissSignals: [],
  tradeSpikeSignals: [],
  tradeSpikeWatches: [],
  tradeSpikeBlockedWatches: [],
  tradeSpikeRegime: {},
  macroNarrativeConfig: null,
  tradeSpikeCoverage: { total: 0, ready: 0, pending: 0, delayed: 0, unavailable: 0 },
  tradeSpikeAlerts: [],
  dismissTradeSpikeAlert: (id) => {
    rememberDismissedTradeSpike(id);
    set((s) => ({ tradeSpikeAlerts: s.tradeSpikeAlerts.filter((alert) => alert.signal.id !== id) }));
  },
  tradeSpikeSound: lsGet("tradeSpikeSound", "0") === "1",
  selectedTradeSpikeId: null,
  selectedTradeWatch: null,
  setTradeSpikeSound: (on) => {
    lsSet("tradeSpikeSound", on ? "1" : "0");
    set({ tradeSpikeSound: on });
  },
  drawerOpen: false,
  drawerTall: false,
  studioTab: "signals",
  mutedStrategies: (() => {
    try {
      const raw = JSON.parse(localStorage.getItem(STRATEGY_MUTES_KEY) || "{}");
      if (raw && typeof raw === "object" && !Array.isArray(raw)) {
        const out: Record<string, boolean> = {};
        for (const [k, v] of Object.entries(raw)) if (typeof v === "boolean") out[k] = v;
        return out;
      }
    } catch {}
    return {};
  })(),
  toggleStrategyMuted: (key) => set((s) => {
    const next = { ...s.mutedStrategies, [key]: !s.mutedStrategies[key] };
    try { localStorage.setItem(STRATEGY_MUTES_KEY, JSON.stringify(next)); } catch {}
    return { mutedStrategies: next };
  }),
  commandOpen: false,

  wsStatus: "CONNECTING",
  syncing: false,
  chartError: null,
  leftEdgePrompt: false,

  data: null,
  conf: null,
  sigData: null,
  liveEngine: null,
  dryPnlTick: null,
  engineLastReceivedAt: 0,
  engineError: null,
  fpData: null,
  liveStats: null,
  domSnapshot: null,
  gexData: null,
  quantData: null,
  quantLoading: false,
  sweepTiming: null,
  sweepRadar: null,
  sweepRadarLoading: false,
  bosRadar: null,
  strategySleeves: null,
  bosAlertsOn: lsGet("bosAlertsOn", "1") !== "0",
  sweepTimerMode: (lsGet("sweepTimerMode", "median") === "danger" ? "danger" : "median"),
  sweepAlertsOn: lsGet("sweepAlertsOn", "1") !== "0",
  sweepAlertLeadMin: (Number(lsGet("sweepAlertLeadMin", "30")) === 15 ? 15 : Number(lsGet("sweepAlertLeadMin", "30")) === 60 ? 60 : 30),
  sweepRadarPack: ((["core", "crypto", "commodities", "indices", "equities", "all"].includes(lsGet("sweepRadarPack", "core")) ? lsGet("sweepRadarPack", "core") : "core") as SweepRadarPack),
  liqZMode: ((["w288_unwin", "w672_unwin", "dual_unwin", "w96_win90"].includes(lsGet("liqZMode", "w288_unwin")) ? lsGet("liqZMode", "w288_unwin") : "w288_unwin") as LiqZMode),

  livePrice: null,
  lastCandleOpen: null,
  lastFundingRatePct: null,
  nextFundingMs: 0,
  lastEma89: null,
  lastEma233: null,
  liveDelta: 0,
  liveMinDelta: 0,
  liveMaxDelta: 0,
  liveFpTick: 0.05,
  ladderView: { modeLbl: "LIVE BAR", subtitle: "Live @aggTrade + Parquet", finNote: null, rows: [] },

  selectedWallIdx: -1,
  selectedSigIdx: -1,
  selectedConfKey: null,
  activeTierTf: null,
  highlightedLevels: [],
  hitLevels: {},
  hitToasts: [],
  replayBarIdx: -1,
  hoverIdx: -1,
  customHudText: null,

  enabledSigTypes: (() => {
    try {
      const saved = lsGet("enabledSigTypes.v3", "");
      if (saved) {
        const parsed = JSON.parse(saved);
        if (Array.isArray(parsed)) return parsed.map(String).filter((x) => !["lqb", "lqr", "krj", "ofb"].includes(x));
      }
    } catch {}
    return ["exh", "trap", "abs", "sdiv"];
  })(),
  sigFilter: "all",
  sigSearch: "",
  wallFilter: "all",
  wallSearch: "",
  liveTradeModeFilter: "ALL",

  globalMinUsd: Number(lsGet("globalMinUsd", lsGet("bigLiqThreshUsd", "50000"))),
  linkThresholds: lsGet("linkThresholds", "1") !== "0",
  setUnifiedThreshold: (usd, sourceKey = "global") => {
    const clean = Math.max(0, Number(usd) || 0);
    set((s) => {
      const link = sourceKey === "global" || s.linkThresholds;
      const nextBigLiq = link || sourceKey === "liq" ? Math.max(0, clean) : s.bigLiqThreshUsd;
      const nextIce = link || sourceKey === "ice" ? Math.max(5000, clean) : s.iceThreshUsd;
      const nextWhales = link || sourceKey === "whale" ? Math.max(1000, clean) : s.whalesMinUsd;
      const nextBookmap = link || sourceKey === "bookmap" ? Math.max(10000, clean) : s.bookmapMinUsd;
      const nextDeep = link || sourceKey === "deep" ? Math.max(5000, clean) : s.deepTradesMinUsd;
      if (link) lsSet("globalMinUsd", String(clean));
      lsSet("bigLiqThreshUsd", String(nextBigLiq));
      lsSet("iceThreshUsd", String(nextIce));
      lsSet("whalesMinUsd", String(nextWhales));
      lsSet("bookmapMinUsd", String(nextBookmap));
      lsSet("deepTradesMinUsd", String(nextDeep));
      // Purge any stale banner/prints/rows below the newly raised threshold immediately!
      const prunedLiqs = nextBigLiq > 0 ? s.liqTapeRows.filter((r) => r.usd >= nextBigLiq) : s.liqTapeRows;
      const prunedDeep = nextDeep > 0 ? s.deepTrades.filter((r) => r.usd >= nextDeep) : s.deepTrades;
      return {
        globalMinUsd: link ? clean : s.globalMinUsd,
        bigLiqThreshUsd: nextBigLiq,
        iceThreshUsd: nextIce,
        whalesMinUsd: nextWhales,
        bookmapMinUsd: nextBookmap,
        deepTradesMinUsd: nextDeep,
        liqTapeRows: prunedLiqs,
        deepTrades: prunedDeep,
        bigLiqBanner: null,
        forcePrints: [],
        bigIceBanner: null,
        bigDeepBanner: null,
      };
    });
  },

  liqTapeRows: [],
  liqTapeScope: "all",
  liqTapeVenue: "all",
  liqTapeSeeded: false,
  bigLiqThreshUsd: Number(lsGet("bigLiqThreshUsd", "50000")),
  soundAlertsOn: lsGet("soundAlertsOn", "1") !== "0",
  bigLiqBanner: null,
  forcePrints: [],

  deepTrades: [],
  deepTradesMinUsd: Number(lsGet("deepTradesMinUsd", lsGet("bigLiqThreshUsd", "50000"))),
  deepTradesSeeded: false,
  bigDeepBanner: null,

  iceEvents: [],
  iceVenue: "all",
  iceStatusFilter: "all",
  iceThreshUsd: Number(lsGet("iceThreshUsd", "10000")),
  iceSoundOn: lsGet("iceSoundOn", "1") !== "0",
  iceSeeded: false,
  bigIceBanner: null,

  whalesData: null,
  whalesLoading: false,
  whalesScope: "sym",
  whalesFilter: "all",
  whalesView: "cg_book",
  whalesMinUsd: Number(lsGet("whalesMinUsd", "25000")),
  customWhaleRaw: lsGet("customWhaleRaw", ""),

  whaleBookmapData: null,
  whaleBookmapLoading: false,
  entityFlowData: null,
  entityFlowLoading: false,
  bookmapMinUsd: Number(lsGet("bookmapMinUsd", "500000")),
  bookmapMarket: "all",
  bookmapExchange: "all",
  bookmapBandPct: 2,
  bookmapShowBids: true,
  bookmapShowAsks: true,
  bookmapShowTrades: lsGet("showTradeBubbles", "1") !== "0",
  bookmapShowCancelled: true,
  selectedBookmapWallId: null,

  laddersData: null,
  laddersLoading: false,
  laddersView: (lsGet("laddersView", "stops") === "liquidations" ? "liquidations" : "stops"),
  laddersGranularity: (["fine", "medium", "coarse"].includes(lsGet("laddersGranularity", "fine")) ? lsGet("laddersGranularity", "fine") as "fine" | "medium" | "coarse" : "fine"),

  setSym: (sym) => {
    const clean = normalizeSym(sym);
    if (!clean || clean === get().sym) return;
    _iceAlerted.clear();
    _deepAlerted.clear();
    set({
      sym: clean,
      highlightedLevels: [],
      selectedConfKey: null,
      activeTierTf: null,
      selectedWallIdx: -1,
      selectedSigIdx: -1,
      replayBarIdx: -1,
      hoverIdx: -1,
      customHudText: null,
      selectedTradeSpikeId: null,
      selectedTradeWatch: null,
      chartError: null,
      data: null,
      conf: null,
      fpData: null,
      sigData: null,
      domSnapshot: null,
      gexData: null,
      quantData: null,
      quantLoading: false,
      sweepTiming: null,
      hitToasts: [],
      livePrice: null,
      lastCandleOpen: null,
      liveStats: null,
      lastFundingRatePct: null,
      nextFundingMs: 0,
      iceEvents: [],
      iceSeeded: false,
      deepTrades: [],
      deepTradesSeeded: false,
      bigDeepBanner: null,
      whalesData: null,
      whaleBookmapData: null,
      entityFlowData: null,
      selectedBookmapWallId: null,
      laddersData: null,
      liveDelta: 0,
      liveMinDelta: 0,
      liveMaxDelta: 0,
      ladderView: {
        modeLbl: "LIVE BAR",
        subtitle: isFxSym(clean) ? `${clean} loading MT5+CME+Kraken ladder...` : `${clean} loading ladder...`,
        finNote: null,
        rows: [],
      },
    });
  },
  setTf: (tf) => set({ tf, replayBarIdx: -1, fpData: null, liveDelta: 0, liveMinDelta: 0, liveMaxDelta: 0 }),
  setWin: (win) => set({ win, replayBarIdx: -1, fpData: null }),
  setModel: (model) => set({ model }),
  setMode: (mode) => set({ mode }),
  setLens: (lens) => set({ lens }),
  setSens: (sensitivity) => set({ sensitivity }),
  setHeatPalette: (heatPalette) => set({ heatPalette }),
  setChartTheme: (chartTheme) => {
    lsSet("chartTheme", chartTheme);
    set({ chartTheme });
  },
  setChartLabels: (chartLabels) => {
    lsSet("chartLabels", chartLabels);
    set({ chartLabels });
  },
  setChartType: (chartType) => set((s) => ({
    chartType,
    subMode: chartType === "fp_liq" && s.subMode === "off" ? "all" : s.subMode,
  })),
  setFpClusterMode: (fpClusterMode) => set({ fpClusterMode }),
  setFpTickMult: (fpTickMult) => set({ fpTickMult }),
  setSubMode: (subMode) => set({ subMode }),
  toggleFlag: (key) => set((s) => {
    const next = !s[key];
    if (key === "showTradeBubbles") {
      lsSet("showTradeBubbles", next ? "1" : "0");
      return { showTradeBubbles: next, bookmapShowTrades: next } as Partial<TerminalState>;
    }
    if (key === "zenMode" && next) {
      return { [key]: next, drawerOpen: false } as Partial<TerminalState>;
    }
    return { [key]: next } as Partial<TerminalState>;
  }),
  setSideTab: (sideTab) => set({ sideTab }),
  setDrawer: (drawerOpen, tab) => set((s) => ({ drawerOpen, studioTab: tab ?? s.studioTab })),
  setDrawerTall: (drawerTall) => set({ drawerTall }),
  setCommandOpen: (commandOpen) => set({ commandOpen }),
  setFilterState: (patch) => {
    if (patch.liqZMode) lsSet("liqZMode", patch.liqZMode);
    if (patch.chartTheme) lsSet("chartTheme", patch.chartTheme);
    if (patch.laddersView) lsSet("laddersView", patch.laddersView);
    if (patch.laddersGranularity) lsSet("laddersGranularity", patch.laddersGranularity);
    if (patch.bubbleScaleMode) lsSet("bubbleScaleMode", patch.bubbleScaleMode);
    if (patch.bubbleMinUsd !== undefined) lsSet("bubbleMinUsd", String(Math.max(0, Number(patch.bubbleMinUsd) || 0)));
    if (patch.showTradeBubbles !== undefined) {
      lsSet("showTradeBubbles", patch.showTradeBubbles ? "1" : "0");
      patch = { ...patch, bookmapShowTrades: patch.showTradeBubbles };
    } else if (patch.bookmapShowTrades !== undefined) {
      lsSet("showTradeBubbles", patch.bookmapShowTrades ? "1" : "0");
      patch = { ...patch, showTradeBubbles: patch.bookmapShowTrades };
    }
    set(patch);
  },
  saveLayout: () => {
    const snap = buildLayoutSnapshot(get());
    try {
      localStorage.setItem(LAYOUT_KEY, JSON.stringify(snap));
    } catch {}
  },

  toggleSigType: (t) => set((s) => {
    const has = s.enabledSigTypes.includes(t);
    const next = has ? s.enabledSigTypes.filter((x) => x !== t) : [...s.enabledSigTypes, t];
    try { localStorage.setItem("enabledSigTypes.v3", JSON.stringify(next)); } catch {}
    return { enabledSigTypes: next };
  }),

  pinLevel: (key, price, side, label, usd, tfs) => set((s) => {
    const already = s.selectedConfKey === key;
    if (already) {
      return { selectedConfKey: null, highlightedLevels: [], selectedWallIdx: -1, customHudText: null };
    }
    let mIdx = -1;
    if (s.data?.walls?.length) {
      mIdx = (s.data.walls as any[]).findIndex(
        (w) => w.side === side && Math.abs(w.price - price) / Math.max(price, 1e-9) <= 0.006
      );
    }
    const pfx = isFxSym(s.sym) ? "" : "$";
    return {
      selectedConfKey: key,
      highlightedLevels: [{ key, price, side, label, usd, tfs }],
      selectedWallIdx: mIdx,
      customHudText: `PINNED LEVEL: ${label} @ ${pfx}${fmtPx(price, s.data?.priceStep, s.data?.priceDecimals)} · Liq ${fmtUsd(usd)}`,
    };
  }),

  focusIcebergLevel: (ev) => set((s) => {
    const key = `ice:${ev.venue}:${ev.side}:${ev.bucketPrice}`;
    const idx = s.highlightedLevels.findIndex((h) => h.key === key);
    if (idx >= 0) {
      const next = [...s.highlightedLevels];
      next.splice(idx, 1);
      return { highlightedLevels: next, customHudText: null };
    }
    const hl: HighlightedLevel = {
      key,
      price: ev.price,
      side: ev.side === "buy" ? "long" : "short",
      label: `ICE ${ev.side.toUpperCase()} ${fmtUsd(ev.totalUsd)} [${ev.venue.toUpperCase()}]`,
      usd: ev.totalUsd,
      tfs: [ev.kind],
    };
    const pfx = isFxSym(s.sym) ? "" : "$";
    return {
      highlightedLevels: [...s.highlightedLevels.filter((x) => !x.key.startsWith("ice:")), hl],
      customHudText: `PINNED ICEBERG: ${ev.side.toUpperCase()} @ ${pfx}${fmtPx(ev.price, s.data?.priceStep, s.data?.priceDecimals)} · ${fmtUsd(ev.totalUsd)} (${ev.fills}x · ${ev.venue.toUpperCase()})`,
    };
  }),

  clearLevelHighlights: () => set((s) => {
    const nextHits: Record<string, HitLevelRecord> = {};
    const prefix = s.sym.toUpperCase() + ":";
    for (const [k, v] of Object.entries(s.hitLevels)) {
      if (!k.startsWith(prefix)) nextHits[k] = v;
    }
    return {
      selectedConfKey: null,
      activeTierTf: null,
      highlightedLevels: [],
      selectedWallIdx: -1,
      selectedSigIdx: -1,
      hitLevels: nextHits,
      hitToasts: [],
      customHudText: null,
    };
  }),

  dismissToast: (id) => set((s) => ({ hitToasts: s.hitToasts.filter((t) => t.id !== id) })),

  evaluateLevelHits: (hi, lo, close, hitTs) => {
    const s = get();
    const c = s.conf;
    if (!c || !Number.isFinite(hi) || !Number.isFinite(lo) || hi <= 0 || lo <= 0) return;
    const step = Number(s.data?.priceStep || 0);
    const candidates: { price: number; side: string; tfs: string[]; usd: number; label: string }[] = [];
    for (const z of c.confluences || []) {
      candidates.push({
        price: Number(z.price),
        side: String(z.side || "short"),
        tfs: Array.isArray(z.tfs) ? z.tfs : [],
        usd: Number(z.combinedUsd || 0),
        label: `STACKED ${String(z.side || "").toUpperCase()} (${(z.tfs || []).join("+")})`,
      });
    }
    for (const tf of ["15m", "1h", "4h"]) {
      const info = c.timeframes?.[tf];
      if (!info) continue;
      for (const w of [...(info.topShorts || []), ...(info.topLongs || [])]) {
        candidates.push({
          price: Number(w.price),
          side: String(w.side || "short"),
          tfs: [tf],
          usd: Number(w.peak_usd || 0),
          label: `${tf.toUpperCase()} ${String(w.side || "").toUpperCase()} TIER`,
        });
      }
    }
    const utcStr = new Date((hitTs || Math.floor(Date.now() / 1000)) * 1000).toISOString().slice(11, 16);
    const updates: Record<string, HitLevelRecord> = {};
    const newToasts: HitToast[] = [];
    const minZoneUsd = s.linkThresholds ? s.globalMinUsd : 0;
    for (const cand of candidates) {
      if (!Number.isFinite(cand.price) || cand.price <= 0) continue;
      if (minZoneUsd > 0 && cand.usd < minZoneUsd) continue;
      const tol = Math.max(cand.price * 0.0012, step * 1.1);
      if (cand.price >= lo - tol && cand.price <= hi + tol) {
        const k = makeLevelKey(s.sym, cand.side, cand.price);
        if (!s.hitLevels[k] && !updates[k]) {
          const distPct = close > 0 ? Number(((cand.price / close - 1) * 100).toFixed(2)) : 0;
          updates[k] = {
            key: k, sym: s.sym, price: cand.price, side: cand.side,
            hitTs, hitUtc: utcStr, distPct, tfs: cand.tfs, usd: cand.usd, label: cand.label,
          };
          const pfx = isFxSym(s.sym) ? "" : "$";
          newToasts.push({
            id: `${k}:${Date.now()}`,
            title: `LEVEL HIT · ${cand.label} ${pfx}${fmtPx(cand.price, step || undefined, s.data?.priceDecimals)}`,
            subtitle: `${fmtUsd(cand.usd)} liquidity zone touched @ ${utcStr} UTC`,
            side: cand.side,
          });
        }
      }
    }
    if (Object.keys(updates).length) {
      set((cur) => ({
        hitLevels: { ...cur.hitLevels, ...updates },
        hitToasts: [...newToasts, ...cur.hitToasts].slice(0, 3),
      }));
    }
  },

  addLiqTapeEvents: (items, isRealtimeWs = false, forcePrintText = null) => {
    const s = get();
    const canAlert = isRealtimeWs || s.liqTapeSeeded;
    const minUsd = Math.max(0, Number(s.bigLiqThreshUsd || 0));
    const added: LiqTapeEvent[] = [];
    let latestBig: LiqTapeEvent | null = null;
    for (const ev of items) {
      if (!ev || ev.usd <= 0 || ev.price <= 0) continue;
      if (minUsd > 0 && ev.usd < minUsd) continue;
      const venueNorm = String(ev.venue || "cg").toLowerCase();
      const evNorm: LiqTapeEvent = { ...ev, venue: venueNorm };
      const key = `${evNorm.t}:${evNorm.sym}:${venueNorm}:${evNorm.side}:${Math.round(evNorm.usd)}`;
      if (_liqSeen.has(key)) continue;
      _liqSeen.add(key);
      if (_liqSeen.size > 1500) {
        _liqSeen.clear();
        for (const old of s.liqTapeRows.slice(0, 200)) {
          _liqSeen.add(`${old.t}:${old.sym}:${old.venue}:${old.side}:${Math.round(old.usd)}`);
        }
      }
      added.push(evNorm);
      const scopeMatch = s.liqTapeScope === "all" || evNorm.sym === s.sym;
      const venueMatch = s.liqTapeVenue === "all" || venueNorm === s.liqTapeVenue;
      if (canAlert && scopeMatch && venueMatch && evNorm.usd >= minUsd) {
        if (!latestBig || evNorm.usd > latestBig.usd) latestBig = evNorm;
      }
    }
    const validForcePrint = forcePrintText && added.some((e) => e.usd >= minUsd) ? forcePrintText : null;
    if (!added.length && !validForcePrint) return;
    set((cur) => {
      const nextRows = added.length
        ? [...added, ...cur.liqTapeRows]
            .filter((r) => minUsd <= 0 || r.usd >= minUsd)
            .sort((a, b) => b.t - a.t || b.usd - a.usd)
            .slice(0, 300)
        : cur.liqTapeRows;
      const nextPrints = validForcePrint
        ? [validForcePrint, ...cur.forcePrints].slice(0, 3)
        : cur.forcePrints;
      const nextBanner = latestBig
        ? {
            text: `BIG ${latestBig.side.toUpperCase()} LIQ: ${latestBig.sym} ${fmtUsd(latestBig.usd)} @ ${fmtPx(latestBig.price)} (${latestBig.venue.toUpperCase()})`,
            isLong: latestBig.side === "long",
          }
        : cur.bigLiqBanner;
      return {
        liqTapeRows: nextRows,
        forcePrints: nextPrints,
        bigLiqBanner: nextBanner,
      };
    });
    if (latestBig) {
      playBigLiqChime(latestBig.side, latestBig.usd, s.soundAlertsOn, false);
    }
  },

  addDeepTradeEvents: (items, allowAlert = false) => {
    const s = get();
    const storeFloor = Math.max(
      10_000,
      Math.min(Number(s.deepTradesMinUsd || 15_000), s.bubbleMinUsd > 0 ? s.bubbleMinUsd : 15_000),
    );
    const alertFloor = Math.max(15_000, Number(s.deepTradesMinUsd || 25_000));
    const map = new Map<string, DeepTradeEvent>();
    for (const prevEv of s.deepTrades) {
      if (prevEv && prevEv.sym === s.sym && prevEv.usd >= storeFloor) map.set(prevEv.id, prevEv);
    }
    let latestBig: DeepTradeEvent | null = null;
    for (const ev of items || []) {
      if (!ev || ev.sym !== s.sym || ev.usd < storeFloor) continue;
      map.set(ev.id, ev);
      if (allowAlert && ev.usd >= alertFloor && !_deepAlerted.has(ev.id)) {
        _deepAlerted.add(ev.id);
        if (_deepAlerted.size > 800) _deepAlerted.clear();
        if (!latestBig || ev.usd > latestBig.usd) latestBig = ev;
      }
    }
    const merged = Array.from(map.values())
      .sort((a, b) => b.t - a.t || b.usd - a.usd)
      .slice(0, 240);
    set((cur) => ({
      deepTrades: merged,
      bigDeepBanner: latestBig
        ? {
            text: `DEEP ${latestBig.tag} ${latestBig.side.toUpperCase()}: ${latestBig.sym} ${fmtUsd(latestBig.usd)} @ ${fmtPx(latestBig.price)} [${latestBig.venue.toUpperCase()}]`,
            isBuy: latestBig.side === "buy",
          }
        : cur.bigDeepBanner,
    }));
    if (latestBig && s.soundAlertsOn) {
      playBigLiqChime(latestBig.side === "buy" ? "short" : "long", latestBig.usd, s.soundAlertsOn, false);
    }
  },

  addIcebergEvents: (items, allowAlert = false) => {
    const s = get();
    const map = new Map<string, IcebergOrderEvent>();
    for (const existing of s.iceEvents) {
      if (existing.sym === s.sym) map.set(existing.id, existing);
    }

    const alertFloor = Math.max(1000, Number(s.iceThreshUsd || 5000));
    let latestBig: IcebergOrderEvent | null = null;
    for (const ev of items) {
      if (!ev || ev.sym !== s.sym || ev.totalUsd <= 0 || ev.price <= 0) continue;
      // Clean deduplication: merge WS and REST episodes that match same (venue, sym, side, bucketPrice) within 25s
      let matchedId = ev.id;
      let targetEv: IcebergOrderEvent = ev;
      for (const [eid, prev] of map.entries()) {
        const sameKey = prev.venue === ev.venue && prev.sym === ev.sym && prev.side === ev.side && Math.abs(prev.bucketPrice - ev.bucketPrice) <= Math.max(prev.price * 0.00025, 1e-6);
        if (sameKey && (eid === ev.id || Math.abs(prev.lastTs - ev.lastTs) <= 25000)) {
          matchedId = eid.endsWith(":ws") && !ev.id.endsWith(":ws") ? ev.id : eid;
          const merged: IcebergOrderEvent = {
            ...prev,
            ...ev,
            id: matchedId,
            totalUsd: Math.max(prev.totalUsd, ev.totalUsd),
            totalQty: Math.max(prev.totalQty, ev.totalQty),
            fills: Math.max(prev.fills, ev.fills),
            depthUsd: ev.depthUsd > 0 ? ev.depthUsd : prev.depthUsd,
            hiddenMult: Math.max(prev.hiddenMult || 0, ev.hiddenMult || 0),
            firstTs: Math.min(prev.firstTs, ev.firstTs),
            lastTs: Math.max(prev.lastTs, ev.lastTs),
          };
          if (eid !== matchedId) map.delete(eid);
          map.set(matchedId, merged);
          targetEv = merged;
          matchedId = "";
          break;
        }
      }
      if (matchedId) {
        map.set(ev.id, ev);
      }
      // Fire alert strictly when episode is >= chosen iceThreshUsd (whether new OR refilled past threshold!)
      if (allowAlert && targetEv.status === "ACTIVE" && targetEv.totalUsd >= alertFloor && !_iceAlerted.has(targetEv.id)) {
        _iceAlerted.add(targetEv.id);
        if (_iceAlerted.size > 600) _iceAlerted.clear();
        if (!latestBig || targetEv.totalUsd > latestBig.totalUsd) latestBig = targetEv;
      }
    }

    const nowMs = Date.now();
    const rows = Array.from(map.values())
      .map((e) => ({ ...e, status: nowMs - e.lastTs <= 65000 ? "ACTIVE" : "FILLED" }))
      .filter((e) => e.totalUsd >= alertFloor)
      .sort((a, b) => (a.status === b.status ? b.lastTs - a.lastTs || b.totalUsd - a.totalUsd : a.status === "ACTIVE" ? -1 : 1))
      .slice(0, 180);

    set((cur) => ({
      iceEvents: rows,
      bigIceBanner: latestBig
        ? {
            text: `ICEBERG ${latestBig.side.toUpperCase()} [${latestBig.kind}]: ${fmtUsd(latestBig.totalUsd)} @ ${fmtPx(latestBig.price)} (${latestBig.fills} fills · ${latestBig.venue.toUpperCase()})`,
            isBuy: latestBig.side === "buy",
          }
        : cur.bigIceBanner,
    }));
    if (latestBig && s.iceSoundOn) {
      playBigLiqChime(latestBig.side === "buy" ? "short" : "long", latestBig.totalUsd, s.iceSoundOn, false);
    }
  },

  showLadderPreview: (lad, subtitle, modeLbl, finNote) => {
    const combined = [...(lad.topRows || [])];
    if (lad.botRows?.length) {
      const seen = new Set(combined.map((r) => r.price));
      for (const r of lad.botRows) if (!seen.has(r.price)) combined.push(r);
    }
    combined.sort((a, b) => b.price - a.price);
    const fullSubtitle =
      lad.pocPrice != null && !subtitle.includes("POC")
        ? `${subtitle} · POC ${fmtPx(lad.pocPrice)}`
        : subtitle;
    set({
      ladderView: {
        modeLbl,
        subtitle: fullSubtitle,
        finNote,
        pocPrice: lad.pocPrice ?? null,
        rows: combined,
      },
    });
  },
}));

function buildLayoutSnapshot(s: Pick<TerminalState, keyof LayoutSnapshot>): LayoutSnapshot {
  return {
    sym: s.sym, tf: s.tf, win: s.win, model: s.model, mode: s.mode,
    lens: s.lens, sensitivity: s.sensitivity, heatPalette: s.heatPalette, chartTheme: s.chartTheme,
    chartLabels: s.chartLabels, chartType: s.chartType, fpClusterMode: s.fpClusterMode,
    fpTickMult: s.fpTickMult, fpShowVa: s.fpShowVa, fpShowImb: s.fpShowImb,
    fpShowFooterStats: s.fpShowFooterStats, subMode: s.subMode,
    showProfile: s.showProfile, showKeyLevels: s.showKeyLevels, showSignals: s.showSignals,
    showIcebergs: s.showIcebergs, showWhaleOrders: s.showWhaleOrders, showSweepTimers: s.showSweepTimers,
    showVwap: s.showVwap, showGex: s.showGex, showEmaRibbon: s.showEmaRibbon,
    showFpDrawer: s.showFpDrawer, zenMode: s.zenMode,
    showTradeBubbles: s.showTradeBubbles, bubbleScaleMode: s.bubbleScaleMode, bubbleMinUsd: s.bubbleMinUsd,
  };
}

// Auto-persist the layout snapshot whenever any layout-relevant state changes,
// so a tuned workspace survives reloads even without an explicit save.
const _LAYOUT_KEYS: (keyof LayoutSnapshot)[] = [
  "sym", "tf", "win", "model", "mode", "lens", "sensitivity", "heatPalette", "chartTheme",
  "chartLabels", "chartType", "fpClusterMode", "fpTickMult", "fpShowVa", "fpShowImb",
  "fpShowFooterStats", "subMode", "showProfile", "showKeyLevels", "showSignals",
  "showIcebergs", "showWhaleOrders", "showSweepTimers", "showVwap", "showGex",
  "showEmaRibbon", "showFpDrawer", "zenMode", "showTradeBubbles", "bubbleScaleMode", "bubbleMinUsd",
];
useTerminalStore.subscribe((state, prev) => {
  let changed = false;
  for (const k of _LAYOUT_KEYS) {
    if (state[k] !== prev[k]) { changed = true; break; }
  }
  if (!changed) return;
  try {
    localStorage.setItem(LAYOUT_KEY, JSON.stringify(buildLayoutSnapshot(state)));
  } catch {}
});
