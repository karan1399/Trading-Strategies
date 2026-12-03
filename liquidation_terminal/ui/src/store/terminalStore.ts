import { create } from "zustand";
import {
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
  LadderPreview,
  LiqTapeEvent,
  SweepRadarPack,
  SweepRadarPayload,
  SweepTimingPayload,
  WhalesPayload,
} from "../types/terminal";
import { fmtPx, fmtUsd, makeLevelKey } from "../utils/formatters";
import { playBigLiqChime } from "../services/audioAlerts";

export type VenueFilter = "all" | "binance" | "okx" | "bybit" | "gate";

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

export interface TerminalState {
  sym: string;
  tf: string;
  win: string;
  model: number;
  mode: "coin" | "pair";
  lens: "both" | "walls" | "heat" | "bands";
  sensitivity: "low" | "med" | "high";
  heatPalette: "deepcharts" | "neon" | "classic";
  chartType: "candles" | "footprint" | "fp_liq";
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

  sideTab: "liq" | "ice" | "dom" | "whales" | "sweep";
  drawerOpen: boolean;
  drawerTall: boolean;
  studioTab: "signals" | "walls" | "conf" | "icebergs" | "live";
  commandOpen: boolean;

  wsStatus: "CONNECTING" | "WS LIVE" | "STALE" | "RECONNECTING" | "REST ONLY";
  syncing: boolean;
  leftEdgePrompt: boolean;

  data: any;
  conf: any;
  sigData: any;
  liveEngine: any;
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
  sweepTiming: SweepTimingPayload | null;
  sweepRadar: SweepRadarPayload | null;
  sweepRadarLoading: boolean;
  sweepTimerMode: "median" | "danger";
  sweepAlertsOn: boolean;
  sweepAlertLeadMin: 15 | 30 | 60;
  sweepRadarPack: SweepRadarPack;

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
  customHudText: string | null;

  enabledSigTypes: string[];
  sigFilter: string;
  sigSearch: string;
  wallFilter: string;
  wallSearch: string;
  liveTradeModeFilter: "ALL" | "LIVE" | "DRY";

  // Liquidations slice
  liqTapeRows: LiqTapeEvent[];
  liqTapeScope: "all" | "sym";
  liqTapeVenue: VenueFilter;
  liqTapeSeeded: boolean;
  bigLiqThreshUsd: number;
  soundAlertsOn: boolean;
  bigLiqBanner: { text: string; isLong: boolean } | null;
  forcePrints: string[];

  // Icebergs slice
  iceEvents: IcebergOrderEvent[];
  iceVenue: VenueFilter;
  iceStatusFilter: "all" | "ACTIVE";
  iceThreshUsd: number;
  iceSoundOn: boolean;
  iceSeeded: boolean;
  bigIceBanner: { text: string; isBuy: boolean } | null;

  // Live Hyperliquid / Hyperdash Whales slice
  whalesData: WhalesPayload | null;
  whalesLoading: boolean;
  whalesScope: "sym" | "all";
  whalesFilter: "all" | "named" | "dir" | "smart";
  whalesView: "orders" | "wallets";
  whalesMinUsd: number;
  customWhaleRaw: string;

  // Actions
  setSym: (sym: string) => void;
  setTf: (tf: string) => void;
  setWin: (win: string) => void;
  setModel: (model: number) => void;
  setMode: (mode: "coin" | "pair") => void;
  setLens: (lens: "both" | "walls" | "heat" | "bands") => void;
  setSens: (sens: "low" | "med" | "high") => void;
  setHeatPalette: (p: "deepcharts" | "neon" | "classic") => void;
  setChartType: (ct: "candles" | "footprint" | "fp_liq") => void;
  setFpClusterMode: (m: FpClusterMode) => void;
  setFpTickMult: (mult: FpTickMult) => void;
  setSubMode: (sm: "all" | "liqs" | "wt" | "oicvd" | "off") => void;
  toggleFlag: (key: "showProfile" | "showKeyLevels" | "showSignals" | "showIcebergs" | "showWhaleOrders" | "showSweepTimers" | "showVwap" | "showGex" | "showEmaRibbon" | "showFpDrawer" | "zenMode" | "fpShowVa" | "fpShowImb" | "fpShowFooterStats") => void;
  setSideTab: (tab: "liq" | "ice" | "dom" | "whales" | "sweep") => void;
  setDrawer: (open: boolean, tab?: "signals" | "walls" | "conf" | "icebergs" | "live") => void;
  setDrawerTall: (tall: boolean) => void;
  setCommandOpen: (open: boolean) => void;
  setFilterState: (patch: Partial<TerminalState>) => void;

  toggleSigType: (t: string) => void;
  pinLevel: (key: string, price: number, side: string, label: string, usd: number, tfs: string[]) => void;
  focusIcebergLevel: (ice: IcebergOrderEvent) => void;
  clearLevelHighlights: () => void;
  dismissToast: (id: string) => void;
  evaluateLevelHits: (hi: number, lo: number, close: number, hitTs: number) => void;

  addLiqTapeEvents: (items: LiqTapeEvent[], isRealtimeWs?: boolean, forcePrintText?: string | null) => void;
  addIcebergEvents: (items: IcebergOrderEvent[], allowAlert?: boolean) => void;
  showLadderPreview: (lad: LadderPreview, title: string, modeLbl: string, finNote: string | null) => void;
}

const _liqSeen = new Set<string>();

function lsGet(k: string, def: string): string {
  try {
    return typeof localStorage !== "undefined" ? (localStorage.getItem(k) ?? def) : def;
  } catch {
    return def;
  }
}

export const useTerminalStore = create<TerminalState>((set, get) => ({
  sym: "SOL",
  tf: "15m",
  win: "7d",
  model: 1,
  mode: "coin",
  lens: "walls",
  sensitivity: "med",
  heatPalette: "deepcharts",
  chartType: "candles",
  fpClusterMode: "bid_ask",
  fpTickMult: 0,
  fpImbRatio: 3.0,
  fpShowVa: true,
  fpShowImb: true,
  fpShowFooterStats: true,
  subMode: "all",

  showProfile: true,
  showKeyLevels: true,
  showSignals: true,
  showIcebergs: true,
  showWhaleOrders: true,
  showSweepTimers: true,
  showVwap: true,
  showGex: true,
  showEmaRibbon: true,
  showFpDrawer: true,
  zenMode: false,

  sideTab: "liq",
  drawerOpen: false,
  drawerTall: false,
  studioTab: "signals",
  commandOpen: false,

  wsStatus: "CONNECTING",
  syncing: false,
  leftEdgePrompt: false,

  data: null,
  conf: null,
  sigData: null,
  liveEngine: null,
  fpData: null,
  liveStats: null,
  domSnapshot: null,
  gexData: null,
  sweepTiming: null,
  sweepRadar: null,
  sweepRadarLoading: false,
  sweepTimerMode: (lsGet("sweepTimerMode", "median") === "danger" ? "danger" : "median"),
  sweepAlertsOn: lsGet("sweepAlertsOn", "1") !== "0",
  sweepAlertLeadMin: (Number(lsGet("sweepAlertLeadMin", "30")) === 15 ? 15 : Number(lsGet("sweepAlertLeadMin", "30")) === 60 ? 60 : 30),
  sweepRadarPack: ((["core", "crypto", "commodities", "indices", "equities", "all"].includes(lsGet("sweepRadarPack", "core")) ? lsGet("sweepRadarPack", "core") : "core") as SweepRadarPack),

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
  customHudText: null,

  enabledSigTypes: ["fin", "trap", "abs", "exh", "div", "sdiv"],
  sigFilter: "all",
  sigSearch: "",
  wallFilter: "all",
  wallSearch: "",
  liveTradeModeFilter: "ALL",

  liqTapeRows: [],
  liqTapeScope: "all",
  liqTapeVenue: "all",
  liqTapeSeeded: false,
  bigLiqThreshUsd: Number(lsGet("bigLiqThreshUsd", "50000")),
  soundAlertsOn: lsGet("soundAlertsOn", "1") !== "0",
  bigLiqBanner: null,
  forcePrints: [],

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
  whalesView: "orders",
  whalesMinUsd: Number(lsGet("whalesMinUsd", "25000")),
  customWhaleRaw: lsGet("customWhaleRaw", ""),

  setSym: (sym) => {
    const clean = sym.trim().toUpperCase().replace(/USDT$/, "");
    if (!clean) return;
    set({
      sym: clean,
      highlightedLevels: [],
      selectedConfKey: null,
      activeTierTf: null,
      selectedWallIdx: -1,
      selectedSigIdx: -1,
      replayBarIdx: -1,
      customHudText: null,
      data: null,
      conf: null,
      fpData: null,
      sigData: null,
      domSnapshot: null,
      gexData: null,
      sweepTiming: null,
      hitToasts: [],
      livePrice: null,
      lastCandleOpen: null,
      iceEvents: [],
      iceSeeded: false,
      whalesData: null,
      liveDelta: 0,
      liveMinDelta: 0,
      liveMaxDelta: 0,
      ladderView: { modeLbl: "LIVE BAR", subtitle: `${clean} loading ladder...`, finNote: null, rows: [] },
    });
  },
  setTf: (tf) => set({ tf, replayBarIdx: -1, fpData: null, liveDelta: 0, liveMinDelta: 0, liveMaxDelta: 0 }),
  setWin: (win) => set({ win, replayBarIdx: -1, fpData: null }),
  setModel: (model) => set({ model }),
  setMode: (mode) => set({ mode }),
  setLens: (lens) => set({ lens }),
  setSens: (sensitivity) => set({ sensitivity }),
  setHeatPalette: (heatPalette) => set({ heatPalette }),
  setChartType: (chartType) => set((s) => ({
    chartType,
    subMode: chartType === "fp_liq" && s.subMode === "off" ? "all" : s.subMode,
  })),
  setFpClusterMode: (fpClusterMode) => set({ fpClusterMode }),
  setFpTickMult: (fpTickMult) => set({ fpTickMult }),
  setSubMode: (subMode) => set({ subMode }),
  toggleFlag: (key) => set((s) => {
    const next = !s[key];
    if (key === "zenMode" && next) {
      return { [key]: next, drawerOpen: false } as Partial<TerminalState>;
    }
    return { [key]: next } as Partial<TerminalState>;
  }),
  setSideTab: (sideTab) => set({ sideTab }),
  setDrawer: (drawerOpen, tab) => set((s) => ({ drawerOpen, studioTab: tab ?? s.studioTab })),
  setDrawerTall: (drawerTall) => set({ drawerTall }),
  setCommandOpen: (commandOpen) => set({ commandOpen }),
  setFilterState: (patch) => set(patch),

  toggleSigType: (t) => set((s) => {
    const has = s.enabledSigTypes.includes(t);
    return { enabledSigTypes: has ? s.enabledSigTypes.filter((x) => x !== t) : [...s.enabledSigTypes, t] };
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
    return {
      selectedConfKey: key,
      highlightedLevels: [{ key, price, side, label, usd, tfs }],
      selectedWallIdx: mIdx,
      customHudText: `PINNED LEVEL: ${label} @ $${fmtPx(price)} · Liq ${fmtUsd(usd)}`,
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
    return {
      highlightedLevels: [...s.highlightedLevels.filter((x) => !x.key.startsWith("ice:")), hl],
      customHudText: `PINNED ICEBERG: ${ev.side.toUpperCase()} @ $${fmtPx(ev.price)} · ${fmtUsd(ev.totalUsd)} (${ev.fills}x · ${ev.venue.toUpperCase()})`,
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
    for (const cand of candidates) {
      if (!Number.isFinite(cand.price) || cand.price <= 0) continue;
      const tol = Math.max(cand.price * 0.0012, step * 1.1);
      if (cand.price >= lo - tol && cand.price <= hi + tol) {
        const k = makeLevelKey(s.sym, cand.side, cand.price);
        if (!s.hitLevels[k] && !updates[k]) {
          const distPct = close > 0 ? Number(((cand.price / close - 1) * 100).toFixed(2)) : 0;
          updates[k] = {
            key: k, sym: s.sym, price: cand.price, side: cand.side,
            hitTs, hitUtc: utcStr, distPct, tfs: cand.tfs, usd: cand.usd, label: cand.label,
          };
          newToasts.push({
            id: `${k}:${Date.now()}`,
            title: `LEVEL HIT · ${cand.label} $${fmtPx(cand.price)}`,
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
    const added: LiqTapeEvent[] = [];
    let latestBig: LiqTapeEvent | null = null;
    for (const ev of items) {
      if (!ev || ev.usd <= 0 || ev.price <= 0) continue;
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
      if (canAlert && scopeMatch && venueMatch && evNorm.usd >= s.bigLiqThreshUsd) {
        if (!latestBig || evNorm.usd > latestBig.usd) latestBig = evNorm;
      }
    }
    if (!added.length && !forcePrintText) return;
    set((cur) => {
      const nextRows = added.length
        ? [...added, ...cur.liqTapeRows].sort((a, b) => b.t - a.t || b.usd - a.usd).slice(0, 300)
        : cur.liqTapeRows;
      const nextPrints = forcePrintText
        ? [forcePrintText, ...cur.forcePrints].slice(0, 3)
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

  addIcebergEvents: (items, allowAlert = false) => {
    const s = get();
    const map = new Map<string, IcebergOrderEvent>();
    for (const existing of s.iceEvents) {
      if (existing.sym === s.sym) map.set(existing.id, existing);
    }

    let latestBig: IcebergOrderEvent | null = null;
    for (const ev of items) {
      if (!ev || ev.sym !== s.sym || ev.totalUsd <= 0 || ev.price <= 0) continue;
      // Clean deduplication: merge WS and REST episodes that match same (venue, sym, side, bucketPrice) within 25s
      let matchedId = ev.id;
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
          matchedId = "";
          break;
        }
      }
      if (matchedId) {
        map.set(ev.id, ev);
        const alertFloor = Math.max(s.iceThreshUsd * 2, 35000);
        if (allowAlert && ev.status === "ACTIVE" && ev.totalUsd >= alertFloor) {
          if (!latestBig || ev.totalUsd > latestBig.totalUsd) latestBig = ev;
        }
      }
    }

    const nowMs = Date.now();
    const rows = Array.from(map.values())
      .map((e) => ({ ...e, status: nowMs - e.lastTs <= 65000 ? "ACTIVE" : "FILLED" }))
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
    set({ ladderView: { modeLbl, subtitle, finNote, rows: combined } });
  },
}));
