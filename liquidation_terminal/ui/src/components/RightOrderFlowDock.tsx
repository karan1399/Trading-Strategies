import React, { useMemo, useState, useSyncExternalStore } from "react";
import {
  Activity,
  BookOpen,
  Check,
  Clock,
  Copy,
  ExternalLink,
  Flame,
  Plus,
  Radar,
  RefreshCw,
  ShieldCheck,
  Snowflake,
  Volume2,
  VolumeX,
  X,
} from "lucide-react";
import { useShallow } from "zustand/react/shallow";
import { ChartController } from "../charts/LegendChartEngine";
import { getApiIssues, subscribeApiHealth } from "../services/terminalApi";
import { playBigLiqChime } from "../services/audioAlerts";
import { loadDeepTrades, loadEntityFlow, loadIcebergs, loadLadders, loadLiqTape, loadSweepRadar, loadSweepTiming, loadWhaleBookmap, loadWhales } from "../services/wsManager";
import { EntityFlowSection } from "./EntityFlowSection";
import { ChromeDisclosure } from "./WorkspaceHeader";
import { WhaleBookmapSection } from "./WhaleBookmapSection";
import { useTerminalStore, VenueFilter } from "../store/terminalStore";
import { ActiveBosWatch, FpSignal, isFxSym } from "../types/terminal";
import { fmtPx, fmtQtyCompact, fmtUsd } from "../utils/formatters";
import { RiskPanel } from "./RiskPanel";
import { InstitutionalFlowsPanel } from "./InstitutionalFlowsPanel";
import { StopsLaddersPanel } from "./StopsLaddersPanel";
import { SweepRadarPanel } from "./SweepRadarPanel";
import { TradeSignalsPanel } from "./TradeSignalsPanel";
import type { LiquidationSpike, TradeSpikeSignal } from "../utils/liquidationSpikeSignal";

interface Props {
  chartCtrl: React.MutableRefObject<ChartController | null>;
  onCloseMobile: () => void;
  onInspectTradeSignal: (signal: TradeSpikeSignal) => void;
  onInspectTradeWatch: (watch: LiquidationSpike) => void;
  onInspectBosWatch: (watch: ActiveBosWatch) => void;
  onInspectBosSignal: (sig: FpSignal) => void;
}

const VENUES: { key: VenueFilter; label: string }[] = [
  { key: "all", label: "ALL" },
  { key: "binance", label: "BN" },
  { key: "okx", label: "OKX" },
  { key: "bybit", label: "BYB" },
  { key: "gate", label: "GATE" },
];

function venueBadgeClass(v: string): string {
  switch (v.toLowerCase()) {
    case "binance": return "text-amber-300 bg-amber-400/10 border-amber-400/25";
    case "okx": return "text-sky-300 bg-sky-400/10 border-sky-400/25";
    case "bybit": return "text-orange-300 bg-orange-400/10 border-orange-400/25";
    case "gate": return "text-emerald-300 bg-emerald-400/10 border-emerald-400/25";
    case "kraken": return "text-violet-300 bg-violet-400/10 border-violet-400/25";
    case "hyperliquid": return "text-teal-300 bg-teal-400/10 border-teal-400/25";
    case "mt5": return "text-cyan-300 bg-cyan-400/10 border-cyan-400/25";
    default: return "text-slate-300 bg-white/5 border-white/10";
  }
}

function venueShort(v: string): string {
  switch (v.toLowerCase()) {
    case "binance": return "BN";
    case "bybit": return "BYB";
    case "gate": return "GATE";
    case "okx": return "OKX";
    case "kraken": return "KRK";
    case "hyperliquid": return "HL";
    case "mt5": return "MT5";
    default: return v.toUpperCase().slice(0, 4);
  }
}

function fmtSignedUsd(v: number | undefined | null): string {
  const n = Number(v || 0);
  if (!Number.isFinite(n) || Math.abs(n) < 1) return "$0";
  return `${n >= 0 ? "+" : "-"}${fmtUsd(Math.abs(n))}`;
}

export const RightOrderFlowDock = React.memo(function RightOrderFlowDock(props: Props) {
  const { chartCtrl, onCloseMobile, onInspectTradeSignal, onInspectTradeWatch, onInspectBosWatch, onInspectBosSignal } = props;
  const s = useTerminalStore(useShallow((state) => ({
    pxDec: state.data?.priceDecimals, pxStep: state.data?.priceStep,
    bigDeepBanner: state.bigDeepBanner, bigIceBanner: state.bigIceBanner, bigLiqBanner: state.bigLiqBanner, bigLiqThreshUsd: state.bigLiqThreshUsd,
    customWhaleRaw: state.customWhaleRaw, deepTrades: state.deepTrades, deepTradesMinUsd: state.deepTradesMinUsd, domSnapshot: state.domSnapshot,
    focusIcebergLevel: state.focusIcebergLevel, gexData: state.gexData, iceEvents: state.iceEvents, iceSoundOn: state.iceSoundOn,
    iceStatusFilter: state.iceStatusFilter, iceThreshUsd: state.iceThreshUsd, iceVenue: state.iceVenue, ladderView: state.ladderView,
    liqTapeRows: state.liqTapeRows, liqTapeScope: state.liqTapeScope, liqTapeVenue: state.liqTapeVenue, liveDelta: state.liveDelta,
    liveFpTick: state.liveFpTick, pinLevel: state.pinLevel, setFilterState: state.setFilterState, setSideTab: state.setSideTab,
    setSym: state.setSym, setUnifiedThreshold: state.setUnifiedThreshold, showFpDrawer: state.showFpDrawer, showWhaleOrders: state.showWhaleOrders,
    sideTab: state.sideTab, soundAlertsOn: state.soundAlertsOn, sweepRadar: state.sweepRadar, sweepTiming: state.sweepTiming,
    sym: state.sym, toggleFlag: state.toggleFlag, tradeSpikeAlertsCount: state.tradeSpikeAlerts.length,
    tradeSpikeWatchesCount: state.tradeSpikeWatches.length,
    whalesData: state.whalesData, whalesFilter: state.whalesFilter,
    whalesLoading: state.whalesLoading, whalesMinUsd: state.whalesMinUsd, whalesScope: state.whalesScope, whalesView: state.whalesView,
    whaleBookmapData: state.whaleBookmapData, entityFlowData: state.entityFlowData, bookmapMinUsd: state.bookmapMinUsd,
    laddersData: state.laddersData,
  })));
  const fxActive = isFxSym(s.sym);
  const pxDec = s.pxDec;
  const pxStep = s.pxStep;
  const [domDepthMode, setDomDepthMode] = useState<"usd" | "venues">("usd");
  const [domViewMode, setDomViewMode] = useState<"dom" | "deep">("dom");
  const [copiedAddr, setCopiedAddr] = useState<string | null>(null);
  const [showAddWallet, setShowAddWallet] = useState(false);
  const [walletAddrInput, setWalletAddrInput] = useState("");
  const [walletNameInput, setWalletNameInput] = useState("");

  // Filtered liquidations — strictly enforce selected threshold + linkFilters floor
  const filteredLiqs = useMemo(() => {
    const minUsd = s.bigLiqThreshUsd > 0 ? s.bigLiqThreshUsd : 0;
    return s.liqTapeRows.filter((e) => {
      if (minUsd > 0 && e.usd < minUsd) return false;
      if (s.liqTapeScope === "sym" && e.sym !== s.sym) return false;
      if (s.liqTapeVenue !== "all" && e.venue !== s.liqTapeVenue) return false;
      return true;
    });
  }, [s.liqTapeRows, s.liqTapeScope, s.liqTapeVenue, s.sym, s.bigLiqThreshUsd]);

  const liqStats = useMemo(() => {
    const byVenue: Record<string, { n: number; usd: number }> = {
      binance: { n: 0, usd: 0 },
      okx: { n: 0, usd: 0 },
      bybit: { n: 0, usd: 0 },
      gate: { n: 0, usd: 0 },
    };
    let longUsd = 0;
    let shortUsd = 0;
    for (const r of filteredLiqs) {
      if (r.side === "long") longUsd += r.usd;
      else shortUsd += r.usd;
      if (byVenue[r.venue]) {
        byVenue[r.venue].n += 1;
        byVenue[r.venue].usd += r.usd;
      }
    }
    return { longUsd, shortUsd, byVenue };
  }, [filteredLiqs]);

  // Filtered icebergs
  const filteredIce = useMemo(() => {
    return s.iceEvents.filter((e) => {
      if (s.iceVenue !== "all" && e.venue !== s.iceVenue) return false;
      if (s.iceStatusFilter === "ACTIVE" && e.status !== "ACTIVE") return false;
      if (e.totalUsd < s.iceThreshUsd) return false;
      return true;
    });
  }, [s.iceEvents, s.iceVenue, s.iceStatusFilter, s.iceThreshUsd]);

  const iceStats = useMemo(() => {
    const byVenue: Record<string, { n: number; usd: number }> = {
      binance: { n: 0, usd: 0 },
      okx: { n: 0, usd: 0 },
      bybit: { n: 0, usd: 0 },
      gate: { n: 0, usd: 0 },
    };
    let buyUsd = 0;
    let sellUsd = 0;
    let activeCount = 0;
    for (const e of filteredIce) {
      if (e.status === "ACTIVE") activeCount += 1;
      if (e.side === "buy") buyUsd += e.totalUsd;
      else sellUsd += e.totalUsd;
      if (byVenue[e.venue]) {
        byVenue[e.venue].n += 1;
        byVenue[e.venue].usd += e.totalUsd;
      }
    }
    return { buyUsd, sellUsd, activeCount, byVenue };
  }, [filteredIce]);

  // Filtered Hyperliquid / Hyperdash Whale Orders & Wallets
  const filteredWhaleOrders = useMemo(() => {
    const rows = s.whalesData?.orders || [];
    return rows.filter((w) => {
      if (w.usd < s.whalesMinUsd) return false;
      if (s.whalesFilter === "named" && !w.hasName) return false;
      if (s.whalesFilter === "dir" && w.styleTag !== "DIR") return false;
      if (s.whalesFilter === "smart" && (w.styleTag !== "DIR" || !(w.isSmartMoney || w.allTimePnlUsd > 0))) return false;
      return true;
    });
  }, [s.whalesData, s.whalesMinUsd, s.whalesFilter]);

  const filteredWhaleWallets = useMemo(() => {
    const rows = s.whalesData?.wallets || [];
    const minUsd = s.whalesMinUsd > 0 ? s.whalesMinUsd : 0;
    return rows.filter((w) => {
      if (minUsd > 0 && (w.buyOrdersUsd + w.sellOrdersUsd) < minUsd) return false;
      if (s.whalesFilter === "named" && !w.hasName) return false;
      if (s.whalesFilter === "smart" && !(w.isSmartMoney || w.allTimePnlUsd > 0)) return false;
      return true;
    });
  }, [s.whalesData, s.whalesFilter, s.whalesMinUsd]);

  const filteredDeepTrades = useMemo(() => {
    const rows = s.deepTrades || [];
    const minUsd = s.deepTradesMinUsd > 0 ? s.deepTradesMinUsd : 0;
    return rows.filter((e) => e.usd >= minUsd);
  }, [s.deepTrades, s.deepTradesMinUsd]);

  const deepTradeStats = useMemo(() => {
    let buyUsd = 0;
    let sellUsd = 0;
    for (const e of filteredDeepTrades) {
      if (e.side === "buy") buyUsd += e.usd;
      else sellUsd += e.usd;
    }
    return { buyUsd, sellUsd };
  }, [filteredDeepTrades]);

  const handleCopyWallet = (addr: string, e: React.MouseEvent) => {
    e.stopPropagation();
    try {
      void navigator.clipboard?.writeText(addr);
      setCopiedAddr(addr);
      window.setTimeout(() => setCopiedAddr((cur) => (cur === addr ? null : cur)), 1400);
    } catch {}
  };

  const handleAddCustomWallet = (e: React.FormEvent) => {
    e.preventDefault();
    const addr = walletAddrInput.trim().toLowerCase();
    if (!/^0x[0-9a-f]{40}$/.test(addr)) return;
    const alias = walletNameInput.trim().replace(/[,:<>]/g, "");
    const tok = alias ? `${addr}:${alias}` : addr;
    const parts = (s.customWhaleRaw || "").split(",").map((x) => x.trim()).filter(Boolean).filter((x) => !x.toLowerCase().startsWith(addr));
    const next = [tok, ...parts].slice(0, 12).join(",");
    try { localStorage.setItem("customWhaleRaw", next); } catch {}
    s.setFilterState({ customWhaleRaw: next });
    setWalletAddrInput("");
    setWalletNameInput("");
    setShowAddWallet(false);
    void loadWhales();
  };

  const apiIssues = useSyncExternalStore(subscribeApiHealth, getApiIssues);
  const issueFor = (endpoint: string) => apiIssues.find(issue => issue.endpoint === `/api/liq/${endpoint}`);
  const activeEndpoint = ({ liq: "tape", ice: "icebergs", dom: domViewMode === "deep" ? "deep-trades" : "dom", whales: "whales", sweep: "sweep-timing" } as Record<string, string>)[s.sideTab];
  const activeIssue = issueFor(activeEndpoint);

  const ladderRows = s.ladderView.rows.slice(0, 16);
  const ladderMaxTot = useMemo(
    () => ladderRows.reduce((m, r) => Math.max(m, r.total), 1e-9),
    [ladderRows],
  );
  const dom = s.domSnapshot;
  const domMaxUsd = useMemo(() => {
    if (!dom) return 1;
    let m = 1;
    for (const r of dom.asks) m = Math.max(m, r.totalUsd);
    for (const r of dom.bids) m = Math.max(m, r.totalUsd);
    return m;
  }, [dom]);

  return (
    <aside className="orderflow-panel" aria-label="Order flow">
      {activeIssue && <div className="flow-api-warning" role="status">
        <strong>Feed incomplete or unavailable</strong>
        <span>{activeIssue.message}</span>
        <span>Retained records may be old; empty rows do not mean zero market activity.</span>
      </div>}
      {/* Top: Footprint Bid x Ask Ladder */}
      {s.showFpDrawer && s.sideTab !== "trade" && s.sideTab !== "institutions" && (
        <div className="footprint-ladder flex flex-col border-b border-white/[0.06] shrink-0">
          <div className="flex items-center justify-between px-2.5 py-1.5 bg-[#0a0d13] border-b border-white/[0.05]">
            <div className="min-w-0">
              <div className="flex items-center gap-1.5">
                <span className="text-[11px] font-semibold text-[#f1f3f8] tracking-tight">Bid × ask ladder</span>
                <span className={`px-1.5 py-[1px] rounded text-[8.5px] font-semibold ${
                  s.ladderView.modeLbl === "LIVE BAR"
                    ? "bg-[#089981]/18 tone-up border border-[#089981]/30"
                    : "bg-white/[0.06] text-[#cbd5e1] border border-white/[0.10]"
                }`}>
                  {s.ladderView.rows.length ? s.ladderView.modeLbl : "NO DATA"}
                </span>
                {s.ladderView.vah != null && s.ladderView.val != null && (
                  <span className="text-[9px] font-mono text-[#8b94a8] tab-num truncate" title="70% Value Area [VAL — VAH]">
                    VA {fmtPx(s.ladderView.val, pxStep, pxDec)}–{fmtPx(s.ladderView.vah, pxStep, pxDec)}
                  </span>
                )}
              </div>
              <div className="text-[10px] text-[#646e82] truncate tab-num">{s.ladderView.subtitle}</div>
            </div>
            <div className="flex items-center gap-2 shrink-0">
              <span className={`font-mono text-[10.5px] font-bold tab-num ${s.liveDelta >= 0 ? "tone-up" : "tone-down"}`}>
                Δ {s.liveDelta >= 0 ? "+" : ""}{fmtQtyCompact(s.liveDelta)}
              </span>
              <button
                onClick={() => s.toggleFlag("showFpDrawer")}
                className="text-[#646e82] hover:text-white p-0.5 rounded"
                title="Hide Footprint Ladder"
              >
                <X className="w-3.5 h-3.5" />
              </button>
            </div>
          </div>

          {s.ladderView.finNote && (
            <div className="px-2.5 py-0.5 text-[9.5px] font-mono font-semibold bg-amber-400/10 text-amber-300 border-b border-amber-400/20 flex items-center justify-between">
              <span>{s.ladderView.finNote}</span>
              <span className="text-[8.5px] text-sky-300/80">300% Imb · POC ★</span>
            </div>
          )}

          <div className="overflow-y-auto px-2 py-1 space-y-0.5 text-[10.5px] font-mono tab-num">
            {ladderRows.length === 0 ? (
              <div className="py-4 text-center text-[11px] text-[#64789c] font-sans">
                Click any candle or switch Footprint to inspect bid × ask rows.
              </div>
            ) : (
              ladderRows.map((row) => {
                const bidPct = Math.round((row.bid / ladderMaxTot) * 100);
                const askPct = Math.round((row.ask / ladderMaxTot) * 100);
                const isPoc =
                  s.ladderView.pocPrice != null
                    ? Math.abs(row.price - s.ladderView.pocPrice) <= Math.max(s.liveFpTick * 0.3, 1e-7)
                    : row.total === ladderMaxTot;
                return (
                  <div
                    key={row.price}
                    className={`grid grid-cols-[1fr_82px_1fr] items-center gap-1 px-1 py-[1.5px] rounded ${
                      isPoc
                        ? "bg-amber-400/12 ring-1 ring-amber-400/45"
                        : row.inVa
                        ? "bg-sky-400/[0.045] hover:bg-sky-400/[0.08]"
                        : "opacity-80 hover:bg-white/[0.03]"
                    }`}
                  >
                    <div className="relative flex justify-end items-center pr-1 h-[16px] overflow-hidden rounded-sm">
                      <div
                        className={`absolute right-0 top-0 bottom-0 ${row.sellImb ? "bg-[#ff3b6b]/55" : "bg-[#ff3b6b]/25"}`}
                        style={{ width: `${bidPct}%` }}
                      />
                      <span
                        className={`relative z-10 ${
                          row.sellImb
                            ? "text-rose-100 font-extrabold underline decoration-rose-400"
                            : row.bid === 0
                            ? "text-amber-300 font-bold"
                            : "text-[#fca5a5]"
                        }`}
                      >
                        {row.bid === 0 ? "0" : fmtQtyCompact(row.bid)}
                      </span>
                    </div>
                    <div className={`text-center font-bold flex items-center justify-center gap-0.5 ${isPoc ? "text-amber-300" : row.inVa ? "text-[#eef4ff]" : "text-[#9db0d1]"}`}>
                      {row.inVa && <span className="w-[2px] h-2.5 rounded-sm bg-sky-400/80 inline-block shrink-0" />}
                      <span>{fmtPx(row.price)}</span>
                    </div>
                    <div className="relative flex justify-start items-center pl-1 h-[16px] overflow-hidden rounded-sm">
                      <div
                        className={`absolute left-0 top-0 bottom-0 ${row.buyImb ? "bg-[#00e5a8]/55" : "bg-[#00e5a8]/25"}`}
                        style={{ width: `${askPct}%` }}
                      />
                      <span
                        className={`relative z-10 ${
                          row.buyImb
                            ? "text-emerald-100 font-extrabold underline decoration-emerald-300"
                            : row.ask === 0
                            ? "text-amber-300 font-bold"
                            : "text-[#6ee7b7]"
                        }`}
                      >
                        {row.ask === 0 ? "0" : fmtQtyCompact(row.ask)}
                      </span>
                    </div>
                  </div>
                );
              })
            )}
          </div>
        </div>
      )}

      {/* Side Dock views — clean Obsidian matte navigation */}
      <div className="orderflow-tabs" role="group" aria-label="Order flow views">
        <button
          id="sideTabTradeBtn"
          aria-pressed={s.sideTab === "trade"}
          aria-label="Trade Signals"
          onClick={() => s.setSideTab("trade")}
          className={`orderflow-tab-btn ${s.sideTab === "trade" ? "text-white" : "text-[#8b94a8]"}`}
        >
          <span>Signals</span>
          {(s.tradeSpikeAlertsCount + s.tradeSpikeWatchesCount) > 0 && (
            <span className="trade-btn-count">{s.tradeSpikeAlertsCount + s.tradeSpikeWatchesCount}</span>
          )}
        </button>
        <ChromeDisclosure className={`flow-views-menu${s.sideTab !== "trade" ? " is-current" : ""}`} label={<>
          <span>Order Flow</span>{s.sideTab !== "trade" && <strong>{{ liq: "Tape", ice: "Ice", dom: "DOM", whales: "Whales", stops: "Stops", sweep: "Sweep", risk: "Risk", institutions: "Inst." }[s.sideTab]}</strong>}
        </>}>{() => <div className="flow-views-list" onClick={(event) => {
          if (!(event.target instanceof Element) || !event.target.closest("button")) return;
          const disclosure = event.currentTarget.closest("details");
          if (disclosure) { disclosure.open = false; disclosure.querySelector("summary")?.focus(); }
        }}>
        <button
          id="sideTabLiqBtn"
          aria-pressed={s.sideTab === "liq"}
          onClick={() => s.setSideTab("liq")}
          className={`orderflow-tab-btn ${s.sideTab === "liq" ? "text-white" : "text-[#8b94a8]"}`}
        >
          <span>Tape</span>
        </button>

        <button
          id="sideTabIceBtn"
          aria-pressed={s.sideTab === "ice"}
          onClick={() => s.setSideTab("ice")}
          className={`orderflow-tab-btn ${s.sideTab === "ice" ? "text-white" : "text-[#8b94a8]"}`}
        >
          <span>Ice</span>
        </button>

        <button
          id="sideTabDomBtn"
          aria-pressed={s.sideTab === "dom"}
          onClick={() => s.setSideTab("dom")}
          className={`orderflow-tab-btn ${s.sideTab === "dom" ? "text-white" : "text-[#8b94a8]"}`}
        >
          <span>DOM</span>
        </button>

        <button
          id="sideTabWhalesBtn"
          aria-pressed={s.sideTab === "whales"}
          onClick={() => {
            s.setSideTab("whales");
            if (!s.whaleBookmapData) void loadWhaleBookmap();
            if (!s.whalesData) void loadWhales();
            if (s.whalesView === "entity_flow" && !s.entityFlowData) void loadEntityFlow();
          }}
          className={`orderflow-tab-btn ${s.sideTab === "whales" ? "text-white" : "text-[#8b94a8]"}`}
        >
          <span>Whales</span>
        </button>

        <button
          id="sideTabInstitutionsBtn"
          aria-pressed={s.sideTab === "institutions"}
          onClick={() => s.setSideTab("institutions")}
          className={`orderflow-tab-btn ${s.sideTab === "institutions" ? "text-white" : "text-[#8b94a8]"}`}
          title="Evidence-backed public institutional addresses; transfers are not trades"
        >Inst.</button>

        <button
          id="sideTabStopsBtn"
          aria-pressed={s.sideTab === "stops"}
          onClick={() => {
            s.setSideTab("stops");
            if (!s.laddersData) void loadLadders();
          }}
          className={`orderflow-tab-btn ${
            s.sideTab === "stops"
              ? "bg-white/[0.10] text-white border-white/[0.16]"
              : "text-[#8b94a8]"
          }`}
          title="Hyperdash-style Stops & Asset-Capped Liquidation Ladders + Domino Cascades"
        >
          <span>Stops</span>
        </button>

        <button
          id="sideTabSweepBtn"
          aria-pressed={s.sideTab === "sweep"}
          onClick={() => {
            s.setSideTab("sweep");
            if (!s.sweepTiming) void loadSweepTiming();
            if (!s.sweepRadar) void loadSweepRadar();
            if (!useTerminalStore.getState().deepTradesSeeded) void loadDeepTrades();
          }}
          className={`orderflow-tab-btn ${
            s.sideTab === "sweep"
              ? "bg-white/[0.10] text-white border-white/[0.16]"
              : "text-[#8b94a8]"
          }`}
          title="Multi-Asset Heatmap Sweep Predictor, Live Countdown Timers & Z-Score > 2 Sweep Records"
        >
          <span>Sweep</span>
        </button>

        <button
          id="sideTabRiskBtn"
          aria-pressed={s.sideTab === "risk"}
          onClick={() => s.setSideTab("risk")}
          className={`orderflow-tab-btn ${
            s.sideTab === "risk"
              ? "bg-white/[0.10] text-white border-white/[0.16]"
              : "text-[#8b94a8]"
          }`}
          title="ATR Structural Position Sizer & Risk Desk"
        >
          <span>Risk</span>
        </button>
        </div>}</ChromeDisclosure>
        <button className="shell-button icon-button mobile-flow-button" onClick={onCloseMobile} aria-label="Back to chart"><X size={16} aria-hidden="true" /></button>
      </div>

      {/* PANEL 1: LIVE FORCED LIQUIDATIONS (kept mounted for selector contracts) */}
      <div id="liveLiqSection" className={`${s.sideTab === "liq" ? "flex" : "hidden"} flex-col flex-1 min-h-0`}>
        <div className="px-2.5 py-2 border-b border-sky-400/[0.10] space-y-1.5 bg-[#0c1424]/70 shrink-0">
          {/* Row 1: Scope + Threshold + Sound */}
          <div className="flex items-center justify-between gap-1.5 flex-wrap">
            <div id="liqScopeGrp" className="inline-flex rounded-lg bg-[#060913]/80 p-0.5 border border-sky-400/[0.14]">
              <button
                onClick={() => { s.setFilterState({ liqTapeScope: "all" }); loadLiqTape(); }}
                className={`px-2 py-0.5 rounded-md text-[10px] font-bold ${
                  s.liqTapeScope === "all" ? "bg-sky-500 text-white" : "text-[#64789c] hover:text-[#eef4ff]"
                }`}
              >
                ALL
              </button>
              <button
                onClick={() => { s.setFilterState({ liqTapeScope: "sym" }); loadLiqTape(); }}
                className={`px-2 py-0.5 rounded-md text-[10px] font-bold ${
                  s.liqTapeScope === "sym" ? "bg-sky-500 text-white" : "text-[#64789c] hover:text-[#eef4ff]"
                }`}
              >
                {s.sym}
              </button>
            </div>

            <div className="flex items-center gap-1">
              <select
                id="liqThreshSel"
                value={s.bigLiqThreshUsd}
                onChange={(e) => {
                  const v = Number(e.target.value);
                  s.setUnifiedThreshold(v, "liq");
                  void loadLiqTape();
                }}
                className="h-6 px-1.5 rounded-md bg-[#060913]/90 border border-sky-400/[0.18] text-[10px] font-mono text-[#eef4ff]"
                aria-label="Liquidation minimum notional"
              >
                <option value={0}>All sizes</option>
                <option value={10000}>&gt;= $10K</option>
                <option value={25000}>&gt;= $25K</option>
                <option value={50000}>&gt;= $50K</option>
                <option value={100000}>&gt;= $100K</option>
                <option value={250000}>&gt;= $250K</option>
                <option value={500000}>&gt;= $500K</option>
                <option value={1000000}>&gt;= $1M</option>
              </select>

              <button
                id="liqSoundBtn"
                onClick={() => {
                  const next = !s.soundAlertsOn;
                  localStorage.setItem("soundAlertsOn", next ? "1" : "0");
                  s.setFilterState({ soundAlertsOn: next });
                }}
                className={`h-6 px-1.5 rounded-md border text-[10px] font-semibold inline-flex items-center gap-1 ${
                  s.soundAlertsOn
                    ? "bg-[#00e5a8]/15 text-[#00e5a8] border-[#00e5a8]/35"
                    : "bg-white/[0.04] text-[#64789c] border-white/10"
                }`}
              >
                {s.soundAlertsOn ? <Volume2 className="w-3 h-3" /> : <VolumeX className="w-3 h-3" />}
                <span>{s.soundAlertsOn ? "ON" : "OFF"}</span>
              </button>

              <button
                id="liqTestSoundBtn"
                onClick={() => {
                  playBigLiqChime("long", Math.max(s.bigLiqThreshUsd, 50000), true, true);
                  s.setFilterState({
                    bigLiqBanner: {
                      text: `AUDIO TEST · ${s.sym} LIQ ALERT >= ${fmtUsd(s.bigLiqThreshUsd)}`,
                      isLong: true,
                    },
                  });
                }}
                className="h-6 px-2 rounded-md bg-sky-500/15 hover:bg-sky-500/25 border border-sky-400/35 text-[10px] font-bold text-sky-200"
              >
                Test
              </button>
            </div>
          </div>

          {/* Row 2: Multi-Venue Filter + Non-truncating 2-row Venue Summary */}
          <div id="liqVenueGrp" className="grid grid-cols-5 gap-1">
            {VENUES.map((v) => (
              <button
                key={v.key}
                onClick={() => s.setFilterState({ liqTapeVenue: v.key })}
                className={`py-1 rounded text-[9.5px] font-bold border transition ${
                  s.liqTapeVenue === v.key
                    ? "bg-sky-500/25 text-sky-200 border-sky-400/45"
                    : "bg-[#060913]/70 text-[#64789c] border-sky-400/[0.10] hover:text-[#eef4ff]"
                }`}
              >
                {v.label}
              </button>
            ))}
          </div>

          <div id="liqVenueSummary" className="grid grid-cols-2 gap-1 text-[9.5px] font-mono">
            {(["binance", "okx", "bybit", "gate"] as const).map((vn) => (
              <div key={vn} className="flex items-center justify-between px-1.5 py-0.5 rounded bg-[#060913]/65 border border-sky-400/[0.08]">
                <span className="font-bold text-[#9db0d1]">{venueShort(vn)} {liqStats.byVenue[vn].n}</span>
                <span className="text-[#eef4ff]">{fmtUsd(liqStats.byVenue[vn].usd)}</span>
              </div>
            ))}
          </div>

          <div className="flex items-center justify-between text-[10px] font-mono pt-0.5">
            <span className="text-[#00e5a8]">Long Liqs: {fmtUsd(liqStats.longUsd)}</span>
            <span className="text-[#ff3b6b]">Short Liqs: {fmtUsd(liqStats.shortUsd)}</span>
          </div>

          <div
            id="bigLiqBanner"
            className={`${s.bigLiqBanner ? "block" : "hidden"} px-2 py-1 rounded-md text-[10px] font-bold border ${
              s.bigLiqBanner?.isLong
                ? "bg-[#00e5a8]/15 text-[#00e5a8] border-[#00e5a8]/35"
                : "bg-[#ff3b6b]/15 text-[#ff8aa6] border-[#ff3b6b]/35"
            }`}
          >
            {s.bigLiqBanner?.text || ""}
          </div>
        </div>

        <div id="liveLiqList" className="flex-1 overflow-y-auto p-1.5 space-y-1 font-mono text-[10.5px]">
          {filteredLiqs.length === 0 ? (
            <div className="liq-empty">
              <Flame size={18} aria-hidden="true" />
              <strong>{issueFor("tape") ? "Liquidation coverage unavailable" : "No matching liquidations"}</strong>
              {fxActive && s.liqTapeScope === "sym"
                ? "Choose All markets to see exchange liquidations."
                : s.bigLiqThreshUsd > 0 ? `Current filter: ${fmtUsd(s.bigLiqThreshUsd)} and above.` : "Waiting for trades from the selected venues."}
            </div>
          ) : (
            filteredLiqs.slice(0, 120).map((ev, idx) => {
              const tStr = new Date(ev.t).toISOString().slice(11, 19);
              const isBig = ev.usd >= s.bigLiqThreshUsd;
              return (
                <div
                  key={`${ev.t}-${ev.sym}-${ev.venue}-${idx}`}
                  onClick={() => {
                    if (ev.sym !== s.sym) s.setSym(ev.sym);
                    else chartCtrl.current?.resetAllScales(false);
                  }}
                  className={`flex items-center justify-between gap-1 px-2 py-1 rounded-lg border cursor-pointer transition ${
                    isBig
                      ? "bg-amber-400/10 border-amber-400/35 hover:bg-amber-400/15"
                      : "bg-[#0f172a]/70 border-sky-400/[0.08] hover:border-sky-400/25"
                  }`}
                >
                  <div className="flex items-center gap-1.5 min-w-0">
                    <span className="text-[#64789c] text-[9.5px] shrink-0">{tStr}</span>
                    <span className="font-bold text-[#eef4ff] shrink-0">{ev.sym}</span>
                    <span
                      className={`px-1 py-[1px] rounded text-[9px] font-bold shrink-0 ${
                        ev.side === "long" ? "bg-[#00e5a8]/15 text-[#00e5a8]" : "bg-[#ff3b6b]/15 text-[#ff5c84]"
                      }`}
                    >
                      {ev.side.toUpperCase()}
                    </span>
                  </div>
                  <div className="flex items-center gap-1.5 shrink-0">
                    <span className="text-[#9db0d1]">
                      @{fmtPx(ev.price, undefined, ev.sym === s.sym ? pxDec : undefined)}
                    </span>
                    <span className={`font-bold ${ev.side === "long" ? "text-[#00e5a8]" : "text-[#ff5c84]"}`}>
                      {fmtUsd(ev.usd)}
                    </span>
                    <span className={`px-1 py-[1px] rounded text-[8.5px] font-bold border ${venueBadgeClass(ev.venue)}`}>
                      {venueShort(ev.venue)}
                    </span>
                  </div>
                </div>
              );
            })
          )}
        </div>
      </div>

      {/* PANEL 2: LIVE MULTI-EXCHANGE ICEBERG ORDERS */}
      <div id="liveIceSection" className={`${s.sideTab === "ice" ? "flex" : "hidden"} flex-col flex-1 min-h-0`}>
        <div className="px-2.5 py-2 border-b border-sky-400/[0.10] space-y-1.5 bg-[#0c1424]/70 shrink-0">
          <div className="flex items-center justify-between gap-1.5">
            <div className="inline-flex rounded-lg bg-[#060913]/80 p-0.5 border border-sky-400/[0.14]">
              <button
                onClick={() => s.setFilterState({ iceStatusFilter: "all" })}
                className={`px-2 py-0.5 rounded-md text-[10px] font-bold ${
                  s.iceStatusFilter === "all" ? "bg-cyan-500 text-slate-950" : "text-[#64789c] hover:text-[#eef4ff]"
                }`}
              >
                ALL
              </button>
              <button
                onClick={() => s.setFilterState({ iceStatusFilter: "ACTIVE" })}
                className={`px-2 py-0.5 rounded-md text-[10px] font-bold ${
                  s.iceStatusFilter === "ACTIVE" ? "bg-cyan-500 text-slate-950" : "text-[#64789c] hover:text-[#eef4ff]"
                }`}
              >
                ACTIVE ({iceStats.activeCount})
              </button>
            </div>

            <div className="flex items-center gap-1">
              <select
                id="iceThreshSel"
                value={s.iceThreshUsd}
                onChange={(e) => {
                  const v = Number(e.target.value);
                  s.setUnifiedThreshold(v, "ice");
                  void loadIcebergs();
                }}
                className="h-6 px-1.5 rounded-md bg-[#060913]/90 border border-sky-400/[0.18] text-[10px] font-mono text-[#eef4ff]"
              >
                <option value={5000}>&gt;= $5K</option>
                <option value={10000}>&gt;= $10K</option>
                <option value={25000}>&gt;= $25K</option>
                <option value={50000}>&gt;= $50K</option>
                <option value={100000}>&gt;= $100K</option>
                <option value={250000}>&gt;= $250K</option>
                <option value={500000}>&gt;= $500K</option>
                <option value={1000000}>&gt;= $1M</option>
              </select>

              <button
                onClick={() => {
                  const next = !s.iceSoundOn;
                  localStorage.setItem("iceSoundOn", next ? "1" : "0");
                  s.setFilterState({ iceSoundOn: next });
                }}
                className={`h-6 px-1.5 rounded-md border text-[10px] font-semibold inline-flex items-center gap-1 ${
                  s.iceSoundOn
                    ? "bg-cyan-400/15 text-cyan-200 border-cyan-400/35"
                    : "bg-white/[0.04] text-[#64789c] border-white/10"
                }`}
              >
                {s.iceSoundOn ? <Volume2 className="w-3 h-3" /> : <VolumeX className="w-3 h-3" />}
              </button>
            </div>
          </div>

          <div id="iceVenueGrp" className="grid grid-cols-5 gap-1">
            {VENUES.map((v) => (
              <button
                key={v.key}
                onClick={() => s.setFilterState({ iceVenue: v.key })}
                className={`py-1 rounded text-[9.5px] font-bold border transition ${
                  s.iceVenue === v.key
                    ? "bg-cyan-400/20 text-cyan-200 border-cyan-400/45"
                    : "bg-[#060913]/70 text-[#64789c] border-sky-400/[0.10] hover:text-[#eef4ff]"
                }`}
              >
                {v.label}
              </button>
            ))}
          </div>

          <div className="grid grid-cols-2 gap-1 text-[9.5px] font-mono">
            {(["binance", "okx", "bybit", "gate"] as const).map((vn) => (
              <div key={vn} className="flex items-center justify-between px-1.5 py-0.5 rounded bg-[#060913]/65 border border-sky-400/[0.08]">
                <span className="font-bold text-[#9db0d1]">{venueShort(vn)} {iceStats.byVenue[vn].n}</span>
                <span className="text-[#eef4ff]">{fmtUsd(iceStats.byVenue[vn].usd)}</span>
              </div>
            ))}
          </div>

          <div className="flex items-center justify-between text-[10px] font-mono">
            <span className="text-cyan-300">Buy Ice: {fmtUsd(iceStats.buyUsd)}</span>
            <span className="text-fuchsia-300">Sell Ice: {fmtUsd(iceStats.sellUsd)}</span>
          </div>

          <div
            id="bigIceBanner"
            className={`${s.bigIceBanner ? "block" : "hidden"} px-2 py-1 rounded-md text-[10px] font-bold border ${
              s.bigIceBanner?.isBuy
                ? "bg-cyan-400/15 text-cyan-200 border-cyan-400/40"
                : "bg-fuchsia-500/15 text-fuchsia-200 border-fuchsia-400/40"
            }`}
          >
            {s.bigIceBanner?.text || ""}
          </div>
        </div>

        <div id="liveIceList" className="flex-1 overflow-y-auto p-1.5 space-y-1.5 font-mono text-[10.5px]">
          {filteredIce.length === 0 ? (
            <div className="py-8 text-center text-[#64789c] font-sans text-[11px] px-3">
              {issueFor("icebergs") ? "Iceberg scan unavailable — check feed diagnostics above." : fxActive
                ? `OTC Spot FX (${s.sym}) runs on MT5/CME/Kraken quote streams — no centralized perp iceberg tape >= ${fmtUsd(s.iceThreshUsd)} detected.`
                : `Scanning Binance, OKX, Bybit & Gate order-book reloads and uniform sub-clips >= ${fmtUsd(s.iceThreshUsd)} for hidden Icebergs...`}
            </div>
          ) : (
            filteredIce.slice(0, 80).map((ev) => {
              const isBuy = ev.side === "buy";
              const isActive = ev.status === "ACTIVE";
              return (
                <div
                  key={ev.id}
                  onClick={() => {
                    s.focusIcebergLevel(ev);
                    chartCtrl.current?.redraw();
                  }}
                  className={`p-2 rounded-xl border cursor-pointer transition ${
                    isBuy
                      ? "bg-cyan-400/[0.06] border-cyan-400/25 hover:border-cyan-400/55"
                      : "bg-fuchsia-500/[0.06] border-fuchsia-400/25 hover:border-fuchsia-400/55"
                  }`}
                >
                  <div className="flex items-center justify-between gap-1">
                    <div className="flex items-center gap-1">
                      <span className={`px-1.5 py-[1px] rounded text-[9px] font-bold ${
                        isBuy ? "bg-cyan-400/20 text-cyan-200" : "bg-fuchsia-500/20 text-fuchsia-200"
                      }`}>
                        {isBuy ? "BUY ICE" : "SELL ICE"}
                      </span>
                      <span className="px-1 py-[1px] rounded text-[8.5px] font-bold bg-white/[0.06] text-[#9db0d1]">
                        {ev.kind}
                      </span>
                      <span className={`px-1 py-[1px] rounded text-[8.5px] font-bold ${
                        isActive ? "bg-[#00e5a8]/15 text-[#00e5a8]" : "bg-white/[0.05] text-[#64789c]"
                      }`}>
                        {ev.status}
                      </span>
                    </div>
                    <span className={`px-1.5 py-[1px] rounded text-[8.5px] font-bold border ${venueBadgeClass(ev.venue)}`}>
                      {venueShort(ev.venue)}
                    </span>
                  </div>

                  <div className="flex items-baseline justify-between mt-1">
                    <span className="text-[12px] font-bold text-[#eef4ff]">@{fmtPx(ev.price, pxStep, pxDec)}</span>
                    <span className={`text-[12px] font-bold ${isBuy ? "text-cyan-300" : "text-fuchsia-300"}`}>
                      {fmtUsd(ev.totalUsd)}
                    </span>
                  </div>

                  <div className="flex items-center justify-between text-[9.5px] text-[#9db0d1] mt-0.5">
                    <span>{ev.fills}x fills · avg {fmtUsd(ev.avgClipUsd)}</span>
                    <span>
                      {ev.depthUsd > 0 ? `Book ${fmtUsd(ev.depthUsd)} (${ev.hiddenMult.toFixed(1)}x)` : "Hidden Sweep"}
                    </span>
                  </div>
                </div>
              );
            })
          )}
        </div>
      </div>

      {/* PANEL 3: VOLBOOK DEEPDOM & DEEP TRADES TAPE */}
      <div id="liveDomSection" className={`${s.sideTab === "dom" ? "flex" : "hidden"} flex-col flex-1 min-h-0`}>
        <div className="px-2.5 py-2 border-b border-sky-400/[0.10] bg-[#0c1424]/70 shrink-0 space-y-1.5">
          <div className="flex items-center justify-between gap-1">
            <div className="min-w-0">
              <div className="text-[11px] font-bold text-[#eef4ff] truncate">
                {domViewMode === "dom" ? "VolBook Consolidated DOM" : "DeepTrades Institutional Tape"}
              </div>
              <div className="text-[9.5px] text-[#64789c] truncate">
                {fxActive
                  ? "Kraken + Hyperliquid HIP-3 + MT5 FX Depth"
                  : "Binance + OKX + Bybit + Gate L2 Depth"}
              </div>
            </div>
            <div className="flex items-center gap-1 shrink-0">
              <div className="inline-flex rounded-md bg-[#060913]/80 p-0.5 border border-sky-400/[0.14] text-[9.5px]">
                <button
                  onClick={() => setDomViewMode("dom")}
                  className={`px-1.5 py-0.5 rounded font-bold ${domViewMode === "dom" ? "bg-sky-500 text-white" : "text-[#64789c]"}`}
                >
                  DOM
                </button>
                <button
                  id="deepTradesModeBtn"
                  onClick={() => { setDomViewMode("deep"); void loadDeepTrades(); }}
                  className={`px-1.5 py-0.5 rounded font-bold ${domViewMode === "deep" ? "bg-cyan-500 text-slate-950" : "text-[#64789c]"}`}
                >
                  Deep ({filteredDeepTrades.length})
                </button>
              </div>
              {domViewMode === "dom" && (
                <div className="inline-flex rounded-md bg-[#060913]/80 p-0.5 border border-sky-400/[0.14] text-[9.5px]">
                  <button
                    onClick={() => setDomDepthMode("usd")}
                    className={`px-1.5 py-0.5 rounded font-bold ${domDepthMode === "usd" ? "bg-sky-500 text-white" : "text-[#64789c]"}`}
                  >
                    USD
                  </button>
                  <button
                    onClick={() => setDomDepthMode("venues")}
                    className={`px-1.5 py-0.5 rounded font-bold ${domDepthMode === "venues" ? "bg-sky-500 text-white" : "text-[#64789c]"}`}
                  >
                    Split
                  </button>
                </div>
              )}
            </div>
          </div>

          {domViewMode === "dom" && dom && (
            <div className="space-y-1">
              <div className="flex items-center justify-between text-[10px] font-mono">
                <span className="text-[#00e5a8]">Bids: {fmtUsd(dom.bidTotalUsd)}</span>
                <span className={`font-bold ${dom.imbalancePct >= 0 ? "text-[#00e5a8]" : "text-[#ff3b6b]"}`}>
                  Imb {dom.imbalancePct >= 0 ? "+" : ""}{dom.imbalancePct.toFixed(1)}%
                </span>
                <span className="text-[#ff3b6b]">Asks: {fmtUsd(dom.askTotalUsd)}</span>
              </div>
              <div className="h-1.5 w-full rounded-full bg-[#ff3b6b]/40 overflow-hidden">
                <div
                  className="h-full bg-[#00e5a8]"
                  style={{ width: `${Math.max(8, Math.min(92, 50 + dom.imbalancePct / 2))}%` }}
                />
              </div>
            </div>
          )}

          {domViewMode === "deep" && (
            <div className="space-y-1">
              <div className="flex items-center justify-between gap-1 text-[10px] font-mono">
                <select
                  id="deepThreshSel"
                  value={s.deepTradesMinUsd}
                  onChange={(e) => {
                    const v = Number(e.target.value);
                    s.setUnifiedThreshold(v, "deep");
                    void loadDeepTrades();
                  }}
                  className="h-6 px-1.5 rounded-md bg-[#060913]/90 border border-cyan-400/30 text-[10px] font-mono text-[#eef4ff]"
                >
                  <option value={25000}>&gt;= $25K</option>
                  <option value={50000}>&gt;= $50K</option>
                  <option value={100000}>&gt;= $100K</option>
                  <option value={250000}>&gt;= $250K</option>
                  <option value={500000}>&gt;= $500K</option>
                  <option value={1000000}>&gt;= $1M</option>
                </select>
                <span className="text-[#00e5a8]">Buy: {fmtUsd(deepTradeStats.buyUsd)}</span>
                <span className="text-[#ff3b6b]">Sell: {fmtUsd(deepTradeStats.sellUsd)}</span>
              </div>
              {s.bigDeepBanner && (
                <div
                  id="bigDeepBanner"
                  className={`px-2 py-1 rounded-md text-[10px] font-bold border ${
                    s.bigDeepBanner.isBuy
                      ? "bg-[#00e5a8]/15 text-[#00e5a8] border-[#00e5a8]/35"
                      : "bg-[#ff3b6b]/15 text-[#ff8aa6] border-[#ff3b6b]/35"
                  }`}
                >
                  {s.bigDeepBanner.text}
                </div>
              )}
            </div>
          )}
        </div>

        <div className="flex-1 overflow-y-auto p-1.5 font-mono text-[10px] space-y-0.5">
          {domViewMode === "deep" ? (
            filteredDeepTrades.length === 0 ? (
              <div className="py-8 text-center text-[#64789c] font-sans text-[11px] px-3">
                {issueFor("deep-trades") ? "Deep-trade coverage unavailable — check feed diagnostics above." : fxActive
                  ? `FX (${s.sym}) OTC tick feed has no block print >= ${fmtUsd(s.deepTradesMinUsd)} yet.`
                  : `Listening for institutional sweeps & block prints >= ${fmtUsd(s.deepTradesMinUsd)} across Binance · OKX · Bybit · Gate...`}
              </div>
            ) : (
              filteredDeepTrades.slice(0, 120).map((ev) => {
                const isBuy = ev.side === "buy";
                const tStr = new Date(ev.t).toISOString().slice(11, 19);
                return (
                  <div
                    key={ev.id}
                    className="flex items-center justify-between gap-1 px-2 py-1 rounded-lg bg-[#0f172a]/70 border border-sky-400/[0.08]"
                  >
                    <div className="flex items-center gap-1.5 min-w-0">
                      <span className="text-[#64789c] text-[9px] shrink-0">{tStr}</span>
                      <span className={`px-1 py-[1px] rounded text-[9px] font-bold shrink-0 ${
                        isBuy ? "bg-[#00e5a8]/15 text-[#00e5a8]" : "bg-[#ff3b6b]/15 text-[#ff5c84]"
                      }`}>
                        {ev.tag === "SWEEP" ? "SWEEP" : ev.tag === "ABSORBED" ? "ABS" : isBuy ? "BUY" : "SELL"}
                      </span>
                      <span className="text-[#9db0d1] truncate">@{fmtPx(ev.price, pxStep, pxDec)}</span>
                    </div>
                    <div className="flex items-center gap-1.5 shrink-0">
                      <span className={`font-bold ${isBuy ? "text-[#00e5a8]" : "text-[#ff5c84]"}`}>
                        {fmtUsd(ev.usd)}
                      </span>
                      <span className={`px-1 py-[1px] rounded text-[8.5px] font-bold border ${venueBadgeClass(ev.venue)}`}>
                        {venueShort(ev.venue)}
                      </span>
                    </div>
                  </div>
                );
              })
            )
          ) : !dom ? (
            <div className="py-8 text-center text-[#64789c] font-sans text-[11px]">{issueFor("dom") ? "DOM unavailable — check feed diagnostics above." : "Loading L2 consolidated DOM..."}</div>
          ) : (
            <>
              {dom.supported === false && dom.bids.length === 0 && dom.asks.length === 0 && (
                <div className="mb-1.5 px-2.5 py-2 rounded-lg bg-[#0f172a]/70 border border-sky-400/15 text-[10px] font-sans text-[#9db0d1]">
                  {dom.reason || `${s.sym} has no centralized CLOB L2 depth; displaying live broker BBO below.`}
                </div>
              )}
              {dom.asks.slice(-14).map((lvl) => (
                <div
                  key={`a-${lvl.price}`}
                  onClick={() => {
                    s.pinLevel(`dom:${lvl.price}`, lvl.price, "short", "DOM ASK WALL", lvl.totalUsd, ["L2"]);
                    chartCtrl.current?.redraw();
                  }}
                  className="relative flex items-center justify-between px-2 py-[2.5px] rounded cursor-pointer hover:bg-white/[0.04] overflow-hidden"
                >
                  <div
                    className="absolute right-0 top-0 bottom-0 bg-[#ff3b6b]/20"
                    style={{ width: `${Math.round((lvl.totalUsd / domMaxUsd) * 100)}%` }}
                  />
                  <span className="relative z-10 font-bold text-[#ff8aa6]">{fmtPx(lvl.price, pxStep, pxDec)}</span>
                  {domDepthMode === "usd" ? (
                    <div className="relative z-10 flex items-center gap-2">
                      <span className="text-[#eef4ff] font-bold">{fmtUsd(lvl.totalUsd)}</span>
                      <span className="text-[#64789c] w-12 text-right">{fmtUsd(lvl.cumUsd)}</span>
                    </div>
                  ) : fxActive ? (
                    <div className="relative z-10 flex items-center gap-1.5 text-[9px] text-[#9db0d1]">
                      <span>KR {fmtUsd(lvl.krUsd || 0)}</span>
                      <span>HL {fmtUsd(lvl.hlUsd || 0)}</span>
                    </div>
                  ) : (
                    <div className="relative z-10 flex items-center gap-1.5 text-[9px] text-[#9db0d1]">
                      <span>BN {fmtUsd(lvl.bnUsd)}</span>
                      <span>OK {fmtUsd(lvl.okxUsd)}</span>
                      <span>BY {fmtUsd(lvl.bybUsd)}</span>
                    </div>
                  )}
                </div>
              ))}

              <div className="my-1 px-2 py-1 rounded-lg bg-[#0f172a] border border-sky-400/30 flex items-center justify-between text-[10.5px]">
                <span className="font-bold text-[#eef4ff]">MID {fxActive ? "" : "$"}{fmtPx(dom.midPrice, pxStep, pxDec)}</span>
                <span className="text-sky-300">Spread {dom.spreadBps.toFixed(2)} bps</span>
              </div>

              {dom.bids.slice(0, 14).map((lvl) => (
                <div
                  key={`b-${lvl.price}`}
                  onClick={() => {
                    s.pinLevel(`dom:${lvl.price}`, lvl.price, "long", "DOM BID WALL", lvl.totalUsd, ["L2"]);
                    chartCtrl.current?.redraw();
                  }}
                  className="relative flex items-center justify-between px-2 py-[2.5px] rounded cursor-pointer hover:bg-white/[0.04] overflow-hidden"
                >
                  <div
                    className="absolute right-0 top-0 bottom-0 bg-[#00e5a8]/20"
                    style={{ width: `${Math.round((lvl.totalUsd / domMaxUsd) * 100)}%` }}
                  />
                  <span className="relative z-10 font-bold text-[#00e5a8]">{fmtPx(lvl.price, pxStep, pxDec)}</span>
                  {domDepthMode === "usd" ? (
                    <div className="relative z-10 flex items-center gap-2">
                      <span className="text-[#eef4ff] font-bold">{fmtUsd(lvl.totalUsd)}</span>
                      <span className="text-[#64789c] w-12 text-right">{fmtUsd(lvl.cumUsd)}</span>
                    </div>
                  ) : fxActive ? (
                    <div className="relative z-10 flex items-center gap-1.5 text-[9px] text-[#9db0d1]">
                      <span>KR {fmtUsd(lvl.krUsd || 0)}</span>
                      <span>HL {fmtUsd(lvl.hlUsd || 0)}</span>
                    </div>
                  ) : (
                    <div className="relative z-10 flex items-center gap-1.5 text-[9px] text-[#9db0d1]">
                      <span>BN {fmtUsd(lvl.bnUsd)}</span>
                      <span>OK {fmtUsd(lvl.okxUsd)}</span>
                      <span>BY {fmtUsd(lvl.bybUsd)}</span>
                    </div>
                  )}
                </div>
              ))}
            </>
          )}
        </div>
      </div>

      {/* PANEL 4: MULTI-VENUE WHALE ORDERBOOK (COINGLASS + BOOKMAP) & HYPERLIQUID WHALES */}
      <div id="liveWhalesSection" className={`${s.sideTab === "whales" ? "flex" : "hidden"} flex-col flex-1 min-h-0`}>
        <div className="px-2.5 py-1.5 border-b border-sky-400/[0.10] bg-[#0c1424]/80 shrink-0 flex items-center justify-between gap-1">
          <div className="min-w-0 flex items-center gap-1.5">
            <span className="text-[11px] font-bold text-[#eef4ff] truncate">Whale Book</span>
            <span className="text-[9px] font-mono px-1.5 py-[1px] rounded bg-teal-400/15 text-teal-200 border border-teal-400/30">
              {s.whalesView === "entity_flow"
                ? (s.entityFlowData?.supported ? `${s.entityFlowData.stopConfidenceScore}%` : "--")
                : s.whaleBookmapData?.supported
                ? `${s.whaleBookmapData.openWalls.filter((w) => (w.remainingUsd || w.usd || 0) >= s.bookmapMinUsd).length}`
                : (s.whalesData ? `${s.whalesData.activeWalletsWithOrders}w` : "--")}
            </span>
          </div>

          <div className="inline-flex rounded-md bg-[#060913]/90 border border-sky-400/[0.14] p-0.5 text-[9px] font-semibold shrink-0">
            <button
              onClick={() => {
                s.setFilterState({ whalesView: "cg_book" });
                if (!s.whaleBookmapData) void loadWhaleBookmap();
              }}
              className={`px-1.5 py-0.5 rounded ${s.whalesView === "cg_book" ? "bg-teal-500/25 text-teal-200" : "text-[#64789c] hover:text-[#eef4ff]"}`}
            >
              Book
            </button>
            <button
              onClick={() => {
                s.setFilterState({ whalesView: "cg_history" });
                if (!s.whaleBookmapData) void loadWhaleBookmap();
              }}
              className={`px-1.5 py-0.5 rounded ${s.whalesView === "cg_history" ? "bg-teal-500/25 text-teal-200" : "text-[#64789c] hover:text-[#eef4ff]"}`}
            >
              Hist
            </button>
            <button
              onClick={() => {
                s.setFilterState({ whalesView: "orders" });
                if (!s.whalesData) void loadWhales();
              }}
              className={`px-1.5 py-0.5 rounded ${s.whalesView === "orders" ? "bg-sky-500/25 text-sky-200" : "text-[#64789c] hover:text-[#eef4ff]"}`}
            >
              HL Ord
            </button>
            <button
              onClick={() => {
                s.setFilterState({ whalesView: "wallets" });
                if (!s.whalesData) void loadWhales();
              }}
              className={`px-1.5 py-0.5 rounded ${s.whalesView === "wallets" ? "bg-sky-500/25 text-sky-200" : "text-[#64789c] hover:text-[#eef4ff]"}`}
            >
              HL Wal
            </button>
            <button
              onClick={() => {
                s.setFilterState({ whalesView: "entity_flow" });
                if (!s.entityFlowData) void loadEntityFlow();
              }}
              className={`px-1.5 py-0.5 rounded ${s.whalesView === "entity_flow" ? "bg-sky-500/25 text-sky-200" : "text-[#64789c] hover:text-[#eef4ff]"}`}
            >
              Entity
            </button>
          </div>
        </div>

        {s.whalesView === "entity_flow" ? (
          <EntityFlowSection />
        ) : (s.whalesView === "cg_book" || s.whalesView === "cg_history") ? (
          <WhaleBookmapSection chartCtrl={chartCtrl} view={s.whalesView} />
        ) : (
        <>
        <div className="px-2.5 py-2 border-b border-sky-400/[0.10] space-y-1.5 bg-[#0c1424]/70 shrink-0">
          <div className="flex items-center justify-between gap-1">
            <span className="text-[10px] font-bold text-[#9db0d1]">HL / Hyperdash ({s.whalesData ? `${s.whalesData.activeWalletsWithOrders}w` : "--"})</span>
            <button
              onClick={() => void loadWhales()}
              title="Refresh Live Hyperliquid Whale Orders"
              className="p-1 rounded bg-[#060913]/80 border border-sky-400/[0.12] text-[#9db0d1] hover:text-[#eef4ff]"
            >
              <RefreshCw className={`w-3 h-3 ${s.whalesLoading ? "animate-spin text-teal-300" : ""}`} />
            </button>
          </div>

          <div className="grid grid-cols-6 gap-1 text-[9px] font-bold">
            <button
              onClick={() => {
                const nxt = s.whalesScope === "sym" ? "all" : "sym";
                s.setFilterState({ whalesScope: nxt });
                window.setTimeout(() => void loadWhales(), 10);
              }}
              className={`col-span-2 py-1 px-1 rounded border truncate transition ${
                s.whalesScope === "sym"
                  ? "bg-sky-500/20 text-sky-200 border-sky-400/45"
                  : "bg-amber-400/15 text-amber-200 border-amber-400/40"
              }`}
              title="Toggle Active Coin vs Multi-Coin Top Whale Orders"
            >
              {s.whalesScope === "sym" ? s.whalesData?.hlCoin || s.sym : "ALL COINS"}
            </button>

            {(["all", "named", "dir", "smart"] as const).map((fk) => (
              <button
                key={fk}
                onClick={() => {
                  const prevFk = s.whalesFilter;
                  s.setFilterState({ whalesFilter: fk });
                  if (fk === "named" || prevFk === "named" || fk === "smart" || prevFk === "smart") {
                    window.setTimeout(() => void loadWhales(), 10);
                  }
                }}
                className={`py-1 rounded border uppercase transition ${
                  s.whalesFilter === fk
                    ? fk === "smart"
                      ? "bg-emerald-400/20 text-emerald-200 border-emerald-400/45"
                      : "bg-teal-400/20 text-teal-200 border-teal-400/45"
                    : "bg-[#060913]/70 text-[#64789c] border-sky-400/[0.10] hover:text-[#eef4ff]"
                }`}
                title={fk === "smart" ? "Filter to Verified Profitable Smart-Money Directional Whales" : undefined}
              >
                {fk}
              </button>
            ))}
          </div>

          <div className="flex items-center justify-between gap-1.5">
            <select
              id="whalesThreshSel"
              value={s.whalesMinUsd}
              onChange={(e) => {
                const val = Number(e.target.value);
                s.setUnifiedThreshold(val, "whale");
                window.setTimeout(() => void loadWhales(), 10);
              }}
              className="h-6 px-1.5 rounded-md bg-[#060913]/90 border border-teal-400/35 text-[10px] font-mono text-[#eef4ff]"
            >
              <option value={10000}>&gt;= $10K</option>
              <option value={25000}>&gt;= $25K</option>
              <option value={50000}>&gt;= $50K</option>
              <option value={100000}>&gt;= $100K</option>
              <option value={250000}>&gt;= $250K</option>
              <option value={500000}>&gt;= $500K</option>
              <option value={1000000}>&gt;= $1M</option>
              <option value={2000000}>&gt;= $2M</option>
              <option value={5000000}>&gt;= $5M</option>
            </select>

            <button
              onClick={() => s.toggleFlag("showWhaleOrders")}
              className={`h-6 px-2 rounded border text-[9.5px] font-bold transition ${
                s.showWhaleOrders
                  ? "bg-teal-400/15 text-teal-200 border-teal-400/40"
                  : "bg-[#060913]/70 text-[#64789c] border-white/10"
              }`}
              title="Toggle Horizontal Whale Order Lines on Chart"
            >
              Chart {s.showWhaleOrders ? "ON" : "OFF"}
            </button>

            <button
              onClick={() => setShowAddWallet((v) => !v)}
              className={`h-6 px-2 rounded border text-[9.5px] font-bold inline-flex items-center gap-0.5 transition ${
                showAddWallet
                  ? "bg-sky-500/20 text-sky-200 border-sky-400/45"
                  : "bg-[#060913]/70 text-[#9db0d1] border-sky-400/[0.15] hover:text-[#eef4ff]"
              }`}
              title="Track Custom Hyperdash / Hyperliquid 0x Wallet"
            >
              <Plus className="w-3 h-3" />
              <span>0x</span>
            </button>
          </div>

          {showAddWallet && (
            <form onSubmit={handleAddCustomWallet} className="p-1.5 rounded-lg bg-[#060913]/95 border border-sky-400/30 space-y-1">
              <input
                type="text"
                value={walletAddrInput}
                onChange={(e) => setWalletAddrInput(e.target.value)}
                placeholder="0x... Hyperliquid / Hyperdash address"
                className="w-full px-2 py-1 rounded bg-[#0a101d] border border-sky-400/20 text-[10px] font-mono text-[#eef4ff] placeholder-[#64789c] focus:outline-none"
              />
              <div className="flex items-center gap-1">
                <input
                  type="text"
                  value={walletNameInput}
                  onChange={(e) => setWalletNameInput(e.target.value)}
                  placeholder="Optional label (e.g. James Wynn)"
                  className="flex-1 px-2 py-1 rounded bg-[#0a101d] border border-sky-400/20 text-[10px] text-[#eef4ff] placeholder-[#64789c] focus:outline-none"
                />
                <button
                  type="submit"
                  className="px-2 py-1 rounded bg-teal-500/25 border border-teal-400/50 text-teal-200 text-[10px] font-bold"
                >
                  Track
                </button>
              </div>
              {s.customWhaleRaw.trim() && (
                <div className="flex flex-wrap gap-1 pt-1">
                  {s.customWhaleRaw.split(",").map((t) => t.trim()).filter(Boolean).map((tok) => {
                    const [cAddr, cLbl] = tok.split(":");
                    return (
                      <button
                        key={tok}
                        type="button"
                        onClick={() => {
                          const nxt = s.customWhaleRaw.split(",").map((x) => x.trim()).filter((x) => x && x !== tok).join(",");
                          try { localStorage.setItem("customWhaleRaw", nxt); } catch {}
                          s.setFilterState({ customWhaleRaw: nxt });
                          window.setTimeout(() => void loadWhales(), 10);
                        }}
                        className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded bg-white/[0.05] border border-sky-400/20 text-[9px] font-mono text-[#9db0d1] hover:text-[#ff8aa6]"
                        title={`Remove custom wallet ${cAddr}`}
                      >
                        <span>{cLbl || `${cAddr.slice(0, 6)}…${cAddr.slice(-4)}`}</span>
                        <X className="w-2.5 h-2.5" />
                      </button>
                    );
                  })}
                </div>
              )}
            </form>
          )}

          {s.whalesData && (
            <div className="grid grid-cols-2 gap-1 text-[9.5px] font-mono pt-0.5">
              <div className="px-2 py-1 rounded bg-[#00e5a8]/10 border border-[#00e5a8]/25 flex justify-between">
                <span className="text-[#9db0d1]">Bids</span>
                <b className="text-[#00e5a8]">{fmtUsd(s.whalesData.buyOrdersUsd || 0)}</b>
              </div>
              <div className="px-2 py-1 rounded bg-[#ff3b6b]/10 border border-[#ff3b6b]/25 flex justify-between">
                <span className="text-[#9db0d1]">Asks</span>
                <b className="text-[#ff8aa6]">{fmtUsd(s.whalesData.sellOrdersUsd || 0)}</b>
              </div>
            </div>
          )}
        </div>

        <div id="liveWhalesList" className="flex-1 overflow-y-auto p-1.5 space-y-1 font-mono text-[10.5px]">
          {s.whalesView === "orders" ? (
            filteredWhaleOrders.length === 0 ? (
              <div className="py-8 text-center text-[#64789c] font-sans text-[11px] px-3">
                {issueFor("whales") ? "Whale coverage unavailable — check feed diagnostics above." : s.whalesLoading
                  ? "Scanning live Hyperliquid / Hyperdash whale books..."
                  : (s.whalesData as any)?.supported === false && s.whalesScope === "sym"
                  ? `${s.sym} is not listed on Hyperliquid Perps. Switch to ALL COINS to inspect active cross-market whales.`
                  : fxActive && s.whalesScope === "sym" && !["EURUSD", "USDJPY", "GBPUSD"].includes(s.sym)
                  ? `${s.sym} has no Hyperliquid HIP-3 FX perp (supported: EURUSD · USDJPY · GBPUSD). Switch to ALL COINS to inspect active whales.`
                  : `No active resting whale orders >= ${fmtUsd(s.whalesMinUsd)} on ${s.whalesScope === "sym" ? (s.whalesData?.hlCoin || s.sym) : "ALL COINS"}. Try a lower filter or switch to ALL COINS.`}
              </div>
            ) : (
              filteredWhaleOrders.slice(0, 120).map((wo) => {
                const isBuy = wo.side === "buy";
                return (
                  <div
                    key={wo.id}
                    onClick={() => {
                      s.pinLevel(
                        `hl:${wo.id}`,
                        wo.price,
                        isBuy ? "long" : "short",
                        `WHALE ${wo.displayName} ${isBuy ? "BID" : "ASK"}`,
                        wo.usd,
                        [wo.styleTag],
                      );
                      chartCtrl.current?.redraw();
                    }}
                    className="px-2 py-1.5 rounded-lg bg-[#0f172a]/75 border border-sky-400/[0.10] hover:border-teal-400/45 cursor-pointer space-y-1"
                  >
                    <div className="flex items-center justify-between gap-1">
                      <div className="flex items-center gap-1 min-w-0">
                        <span
                          className={`px-1.5 py-[1px] rounded text-[9.5px] font-bold truncate max-w-[132px] ${
                            wo.hasName
                              ? "bg-teal-400/15 text-teal-200 border border-teal-400/35"
                              : "bg-slate-500/20 text-slate-200 border border-slate-400/30"
                          }`}
                          title={`${wo.displayName} (${wo.address}) · Equity ${fmtUsd(wo.accountValueUsd)} · All-Time PnL ${fmtSignedUsd(wo.allTimePnlUsd)}`}
                        >
                          {wo.displayName}
                        </span>
                        {wo.tierTag && (wo.tierTag === "APEX" || wo.tierTag === "PRO" || wo.tierTag === "DEGEN") && (
                          <span className={`px-1 py-[1px] rounded text-[8px] font-bold ${
                            wo.tierTag === "APEX"
                              ? "bg-emerald-400/20 text-emerald-200 border border-emerald-400/35"
                              : wo.tierTag === "PRO"
                              ? "bg-cyan-400/15 text-cyan-200 border border-cyan-400/30"
                              : "bg-rose-500/20 text-rose-300 border border-rose-400/35"
                          }`}>
                            {wo.tierTag}
                          </span>
                        )}
                        <span className={`px-1 py-[1px] rounded text-[8.5px] font-bold ${
                          wo.styleTag === "DIR"
                            ? "bg-amber-400/15 text-amber-300 border border-amber-400/30"
                            : wo.styleTag === "MM"
                            ? "bg-sky-400/15 text-sky-300 border border-sky-400/30"
                            : "bg-fuchsia-400/15 text-fuchsia-300 border border-fuchsia-400/30"
                        }`}>
                          {wo.styleTag}
                        </span>
                      </div>

                      <div className="flex items-center gap-1 shrink-0 text-[#64789c]">
                        <span className="text-[9px] text-[#9db0d1]">Eq {fmtUsd(wo.accountValueUsd)}</span>
                        <button
                          onClick={(e) => handleCopyWallet(wo.address, e)}
                          title={`Copy wallet ${wo.address}`}
                          className="p-0.5 rounded hover:bg-white/10 hover:text-[#eef4ff]"
                        >
                          {copiedAddr === wo.address ? <Check className="w-2.5 h-2.5 text-[#00e5a8]" /> : <Copy className="w-2.5 h-2.5" />}
                        </button>
                        <a
                          href={wo.hyperdashUrl}
                          target="_blank"
                          rel="noreferrer"
                          onClick={(e) => e.stopPropagation()}
                          title="Inspect Whale on Hyperdash"
                          className="p-0.5 rounded hover:bg-white/10 hover:text-cyan-300"
                        >
                          <ExternalLink className="w-2.5 h-2.5" />
                        </a>
                      </div>
                    </div>

                    <div className="flex items-center justify-between gap-1">
                      <div className="flex items-center gap-1.5 min-w-0">
                        {s.whalesScope === "all" && (
                          <span className="text-[9.5px] font-bold text-amber-300">{wo.sym}</span>
                        )}
                        <span className={`px-1 py-[1px] rounded text-[9px] font-bold ${
                          isBuy ? "bg-[#00e5a8]/15 text-[#00e5a8]" : "bg-[#ff3b6b]/15 text-[#ff8aa6]"
                        }`}>
                          {isBuy ? "BUY" : "SELL"}
                        </span>
                        <span className="text-[#eef4ff] font-bold">@{fmtPx(wo.price)}</span>
                        {wo.distPct != null && (
                          <span className="text-[9px] text-[#64789c]">
                            ({wo.distPct >= 0 ? "+" : ""}{wo.distPct.toFixed(2)}%)
                          </span>
                        )}
                      </div>

                      <span className={`font-bold shrink-0 ${isBuy ? "text-[#00e5a8]" : "text-[#ff8aa6]"}`}>
                        {fmtUsd(wo.usd)}
                      </span>
                    </div>

                    {(wo.allTimePnlUsd !== 0 || (wo.marginUsedPct ?? 0) > 0 || (wo.effLeverage ?? 0) > 0) && (
                      <div className="flex items-center justify-between text-[8.5px] text-[#64789c]">
                        <span>
                          All-Time:{" "}
                          <b className={wo.allTimePnlUsd >= 0 ? "text-[#00e5a8]" : "text-[#ff8aa6]"}>
                            {fmtSignedUsd(wo.allTimePnlUsd)}
                          </b>
                        </span>
                        <span>
                          {(wo.effLeverage ?? 0) > 0 ? `${wo.effLeverage!.toFixed(1)}x` : ""}
                          {(wo.marginUsedPct ?? 0) > 0 ? ` · Mrg ${wo.marginUsedPct!.toFixed(0)}%` : ""}
                          {wo.winPosPct != null ? ` · Win ${wo.winPosPct.toFixed(0)}%` : ""}
                        </span>
                      </div>
                    )}

                    {wo.posSide && wo.posUsd != null && (
                      <div className="text-[9px] text-[#9db0d1] flex items-center justify-between border-t border-white/[0.05] pt-0.5">
                        <span>
                          Pos:{" "}
                          <b className={wo.posSide === "long" ? "text-[#00e5a8]" : "text-[#ff8aa6]"}>
                            {wo.posSide.toUpperCase()} {fmtUsd(wo.posUsd)}
                          </b>{" "}
                          {wo.posEntryPx ? `@ ${fmtPx(wo.posEntryPx)}` : ""}
                        </span>
                        {wo.posLiqPx ? <span className="text-amber-300/85">Liq {fmtPx(wo.posLiqPx)}</span> : null}
                      </div>
                    )}
                  </div>
                );
              })
            )
          ) : filteredWhaleWallets.length === 0 ? (
            <div className="py-8 text-center text-[#64789c] font-sans text-[11px]">
              No active Hyperliquid wallets found with matching orders or positions.
            </div>
          ) : (
            filteredWhaleWallets.slice(0, 60).map((w) => (
              <div
                key={w.address}
                className="px-2 py-1.5 rounded-lg bg-[#0f172a]/75 border border-sky-400/[0.10] space-y-1"
              >
                <div className="flex items-center justify-between gap-1">
                  <div className="flex items-center gap-1 min-w-0">
                    <span
                      className={`px-1.5 py-[1px] rounded text-[9.5px] font-bold truncate max-w-[155px] ${
                        w.hasName
                          ? "bg-teal-400/15 text-teal-200 border border-teal-400/35"
                          : "bg-slate-500/20 text-slate-200 border border-slate-400/30"
                      }`}
                    >
                      {w.displayName}
                    </span>
                    <span className="text-[9px] text-[#9db0d1]">Eq {fmtUsd(w.accountValueUsd)}</span>
                  </div>
                  <div className="flex items-center gap-1 shrink-0 text-[#64789c]">
                    <button
                      onClick={(e) => handleCopyWallet(w.address, e)}
                      title={`Copy wallet ${w.address}`}
                      className="p-0.5 rounded hover:bg-white/10 hover:text-[#eef4ff]"
                    >
                      {copiedAddr === w.address ? <Check className="w-2.5 h-2.5 text-[#00e5a8]" /> : <Copy className="w-2.5 h-2.5" />}
                    </button>
                    <a
                      href={w.hyperdashUrl}
                      target="_blank"
                      rel="noreferrer"
                      title="Open on Hyperdash"
                      className="p-0.5 rounded hover:bg-white/10 hover:text-cyan-300"
                    >
                      <ExternalLink className="w-2.5 h-2.5" />
                    </a>
                  </div>
                </div>

                <div className="flex items-center justify-between text-[9.5px]">
                  <span className="text-[#64789c]">
                    {w.orderCount} resting
                    {w.allTimePnlUsd !== 0 ? (
                      <>
                        {" · PnL "}
                        <b className={w.allTimePnlUsd >= 0 ? "text-[#00e5a8]" : "text-[#ff8aa6]"}>
                          {fmtSignedUsd(w.allTimePnlUsd)}
                        </b>
                      </>
                    ) : null}
                  </span>
                  <div className="flex items-center gap-2">
                    <span className="text-[#00e5a8]">B {fmtUsd(w.buyOrdersUsd)}</span>
                    <span className="text-[#ff8aa6]">S {fmtUsd(w.sellOrdersUsd)}</span>
                  </div>
                </div>
                {((w.marginUsedPct ?? 0) > 0 || (w.openPosCount ?? 0) > 0) && (
                  <div className="flex items-center justify-between text-[8.5px] text-[#64789c]">
                    <span>
                      {(w.effLeverage ?? 0) > 0 ? `Lev ${w.effLeverage!.toFixed(1)}x` : "Spot/1x"}
                      {(w.marginUsedPct ?? 0) > 0 ? ` · Margin ${w.marginUsedPct!.toFixed(0)}%` : ""}
                    </span>
                    {(w.openPosCount ?? 0) > 0 && (
                      <span>
                        Win {w.winPosCount ?? 0}/{w.openPosCount}
                        {w.totalUpnlUsd ? ` (${fmtSignedUsd(w.totalUpnlUsd)})` : ""}
                      </span>
                    )}
                  </div>
                )}

                {w.positions.length > 0 && (
                  <div className="space-y-0.5 border-t border-white/[0.05] pt-1">
                    {w.positions.slice(0, 3).map((p) => (
                      <div key={`${w.address}:${p.coin}`} className="flex items-center justify-between text-[9px] text-[#9db0d1]">
                        <span>
                          <b className="text-[#eef4ff]">{p.sym}</b>{" "}
                          <span className={p.side === "long" ? "text-[#00e5a8]" : "text-[#ff8aa6]"}>
                            {p.side.toUpperCase()} {fmtUsd(p.usd)}
                          </span>
                        </span>
                        <span>@{fmtPx(p.entryPx)}{p.liqPx ? ` · Liq ${fmtPx(p.liqPx)}` : ""}</span>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            ))
          )}
        </div>
        </>
        )}
      </div>

      {s.sideTab === "institutions" && <InstitutionalFlowsPanel />}

      {s.sideTab === "stops" && <StopsLaddersPanel chartCtrl={chartCtrl} />}

      {/* PANEL 5: MULTI-ASSET LIQUIDATION SWEEP PREDICTOR & REVERSE COUNTDOWN TIMER */}
      {s.sideTab === "sweep" && <SweepRadarPanel chartCtrl={chartCtrl} />}
      {s.sideTab === "risk" && <RiskPanel />}
      {s.sideTab === "trade" && (
        <TradeSignalsPanel
          onInspect={onInspectTradeSignal}
          onInspectWatch={onInspectTradeWatch}
          onInspectBosWatch={onInspectBosWatch}
          onInspectBosSignal={onInspectBosSignal}
        />
      )}

      {/* Quick Footer Telemetry Strip */}
      <div className="px-2.5 py-1.5 border-t border-sky-400/[0.12] bg-[#060913]/85 flex items-center justify-between text-[10px] font-mono text-[#64789c] shrink-0">
        <span className="inline-flex items-center gap-1">
          <Activity className="w-3 h-3 text-[#00e5a8]" />
          <span>{fxActive ? "MT5 · Kraken · HL · CME" : "Multi-venue order flow"}</span>
        </span>
        {s.gexData?.available ? (
          <span className={s.gexData.regime?.startsWith("POSITIVE") ? "text-[#00e5a8]" : "text-[#ff8aa6]"}>
            GEX {s.gexData.regime?.startsWith("POSITIVE") ? "+PIN" : "-VOL"} Flip {fxActive ? "" : "$"}{fmtPx(s.gexData.gammaFlipPrice || 0, pxStep, pxDec)}
          </span>
        ) : (
          <span>UTC</span>
        )}
      </div>
    </aside>
  );
});
