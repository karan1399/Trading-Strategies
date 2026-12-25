import React, { useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import { Activity, Bell, ChevronLeft, ChevronRight, Clock, Pause, Play, Radio, RotateCcw, SkipForward, X, ZoomIn, ZoomOut } from "lucide-react";
import { useShallow } from "zustand/react/shallow";
import { AnimatePresence } from "framer-motion";
import {
  ChartController,
  HoverHudPayload,
  HoverWallState,
  mountLegendCharts,
} from "./charts/LegendChartEngine";
import { ApiHealthBanner } from "./components/ApiHealthBanner";
import { BottomAnalyticsDrawer } from "./components/BottomAnalyticsDrawer";
import { CommandPaletteModal } from "./components/CommandPaletteModal";
import { LeftToolRail } from "./components/LeftToolRail";
import { RightOrderFlowDock } from "./components/RightOrderFlowDock";
import { ChartToolbar, ChromeDisclosure, TopCardsDock, WorkspaceHeader } from "./components/WorkspaceHeader";
import { getApiIssues } from "./services/terminalApi";
import { monitorTradeSpikes } from "./services/tradeSpikeMonitor";
import {
  disconnectAllWs,
  evaluateSweepZoneAlerts,
  loadAll,
  loadChart,
  loadDeepTrades,
  loadDomSnapshot,
  loadDryTick,
  loadFootprintBars,
  loadIcebergs,
  loadLadders,
  loadLiqTape,
  loadLiveEngine,
  loadQuantTelemetry,
  loadSweepRadar,
  loadSweepTiming,
  loadWhaleBookmap,
  loadEntityFlow,
  loadWhales,
  refreshLiveStats,
  retryDegradedWave2,
} from "./services/wsManager";
import { useTerminalStore } from "./store/terminalStore";
import { ActiveBosWatch, FpSignal, isFxSym } from "./types/terminal";
import { bosConfirmedAt, displayedBosPlan } from "./utils/bosPlan";
import { LiquidationSpike, POLARITY_LABEL, SPIKE_BAR_SECONDS, TradeSpikeSignal, spikePolarity, tradeSpikeBracketMultipliers } from "./utils/liquidationSpikeSignal";
import {
  computeLiveZoneCountdownSec,
  fmtPx,
  fmtReverseTimer,
  fmtUsd,
  formatCandleCountdown,
} from "./utils/formatters";

const popupUtcTime = new Intl.DateTimeFormat("en-GB", {
  timeZone: "UTC",
  month: "short",
  day: "numeric",
  hour: "2-digit",
  minute: "2-digit",
});
function formatPopupUtc(sec: number): string {
  return `${popupUtcTime.format(sec * 1000)} UTC`;
}

interface ExternalSlot<T> {
  get: () => T;
  set: (next: T) => void;
  sub: (cb: () => void) => () => void;
}
function createExternalSlot<T>(initial: T): ExternalSlot<T> {
  let val = initial;
  const listeners = new Set<() => void>();
  return {
    get: () => val,
    set: (next: T) => {
      if (Object.is(val, next)) return;
      val = next;
      for (const fn of listeners) fn();
    },
    sub: (cb: () => void) => {
      listeners.add(cb);
      return () => { listeners.delete(cb); };
    },
  };
}

const HoverReadoutSlot = React.memo(function HoverReadoutSlot({
  slot,
  fallback,
}: {
  slot: ExternalSlot<HoverHudPayload | null>;
  fallback: string;
}) {
  const hoverHud = useSyncExternalStore(slot.sub, slot.get);
  return (
    <>
      {hoverHud?.ohlcHtml ? (
        <span className="truncate text-[#eef4ff]" dangerouslySetInnerHTML={{ __html: hoverHud.ohlcHtml }} />
      ) : (
        <span className="truncate text-[#9db0d1]">{fallback}</span>
      )}
      {hoverHud?.fpSummary && (
        <div className="hidden md:inline-flex items-center gap-1 flex-wrap">
          <span className="hud-chip text-amber-300 border-amber-400/30">
            POC {fmtPx(hoverHud.fpSummary.poc)}
          </span>
          <span className="hud-chip text-sky-300 border-sky-400/30">
            VA {fmtPx(hoverHud.fpSummary.val)}–{fmtPx(hoverHud.fpSummary.vah)}
          </span>
          <span className={`hud-chip ${hoverHud.fpSummary.delta >= 0 ? "text-[#00e5a8] border-[#00e5a8]/30" : "text-[#ff3b6b] border-[#ff3b6b]/30"}`}>
            Δ {hoverHud.fpSummary.delta >= 0 ? "+" : ""}{hoverHud.fpSummary.delta.toFixed(1)} ({hoverHud.fpSummary.deltaPct >= 0 ? "+" : ""}{hoverHud.fpSummary.deltaPct.toFixed(1)}%)
          </span>
          <span className="hud-chip text-cyan-200 border-cyan-400/25">
            CumΔ {hoverHud.fpSummary.cumDelta >= 0 ? "+" : ""}{hoverHud.fpSummary.cumDelta.toFixed(1)}
          </span>
          {hoverHud.fpSummary.imbCount > 0 && (
            <span className="hud-chip text-violet-200 border-violet-400/35">
              Imb {hoverHud.fpSummary.imbCount}
            </span>
          )}
          {hoverHud.fpSummary.auctionTag && (
            <span className="hud-chip text-amber-200 border-amber-400/35">
              {hoverHud.fpSummary.auctionTag}
            </span>
          )}
        </div>
      )}
    </>
  );
});

const SubpaneLiqLabelSlot = React.memo(function SubpaneLiqLabelSlot({
  slot,
  subMode,
}: {
  slot: ExternalSlot<HoverHudPayload | null>;
  subMode: string;
}) {
  const hoverHud = useSyncExternalStore(slot.sub, slot.get);
  return (
    <span>
      {subMode === "oicvd" ? "Open interest · cumulative delta" : "Aggregated liquidations"}{" "}
      {hoverHud?.subLiqText ? `· ${hoverHud.subLiqText}` : ""}
    </span>
  );
});

const FloatingHoverInspector = React.memo(function FloatingHoverInspector({
  slot,
  sym,
  tf,
  priceStep,
  priceDecimals,
  mainElRef,
}: {
  slot: ExternalSlot<HoverWallState>;
  sym: string;
  tf: string;
  priceStep?: number;
  priceDecimals?: number;
  mainElRef: React.RefObject<HTMLDivElement | null>;
}) {
  const hoverWall = useSyncExternalStore(slot.sub, slot.get);
  const pfx = isFxSym(sym) ? "" : "$";
  if (hoverWall.bubble) {
    const b = hoverWall.bubble;
    const buyPct = Math.round(b.buyShare * 100);
    const sellPct = Math.max(0, 100 - buyPct);
    const isBuy = b.side === "buy";
    const tagTone = b.tag === "ABSORBED"
      ? "text-amber-300 border-amber-400/45 bg-amber-500/15"
      : b.tag === "BATTLE"
        ? "text-violet-300 border-violet-400/45 bg-violet-500/15"
        : isBuy
          ? "text-[#00e5a8] border-[#00e5a8]/40 bg-[#00e5a8]/15"
          : "text-[#ff8aa6] border-[#ff4d6d]/40 bg-[#ff4d6d]/15";
    return (
      <div
        id="bubbleHoverCard"
        style={{
          left: Math.max(8, Math.min((mainElRef.current?.clientWidth ?? 280) - 270, hoverWall.x + 18)),
          top: Math.max(12, Math.min((mainElRef.current?.clientHeight ?? 420) - 180, hoverWall.y - 16)),
        }}
        className="pointer-events-none absolute z-30 w-64 p-2.5 rounded-lg bg-[#0d111a]/95 border border-white/[0.14] shadow-2xl text-[10.5px] font-mono backdrop-blur-md space-y-1.5"
      >
        <div className="flex items-center justify-between gap-1.5 pb-1 border-b border-white/[0.08]">
          <span className={`px-1.5 py-0.5 rounded border text-[9px] font-extrabold ${tagTone}`}>
            {b.tag} · {isBuy ? "BUY" : "SELL"}
          </span>
          <span className="text-[#ffffff] font-extrabold">{fmtUsd(b.totalUsd)}</span>
        </div>
        <div className="space-y-0.5">
          <div className="flex items-center justify-between text-[9.5px] tab-num">
            <span className="text-[#00e5a8] font-bold">Buy {buyPct}% ({fmtUsd(b.buyUsd)})</span>
            <span className="text-[#ff8aa6] font-bold">{sellPct}% ({fmtUsd(b.sellUsd)})</span>
          </div>
          <div className="w-full h-1.5 rounded-full bg-[#1a2232] overflow-hidden flex">
            <div style={{ width: `${buyPct}%` }} className="h-full bg-[#00e5a8]" />
            <div style={{ width: `${sellPct}%` }} className="h-full bg-[#ff4d6d]" />
          </div>
        </div>
        <div className="grid grid-cols-2 gap-y-0.5 text-[10px] tab-num">
          <span className="text-[#8b94a8]">Price</span>
          <span className="text-right text-[#f1f3f8] font-semibold">{pfx}{fmtPx(b.price, priceStep, priceDecimals)}</span>
          <span className="text-[#8b94a8]">Net Delta</span>
          <span className={`text-right font-bold ${b.netDeltaUsd >= 0 ? "text-[#00e5a8]" : "text-[#ff8aa6]"}`}>
            {b.netDeltaUsd >= 0 ? "+" : "-"}{fmtUsd(Math.abs(b.netDeltaUsd))}
          </span>
          <span className="text-[#8b94a8]">Empirical Z</span>
          <span className="text-right text-sky-300 font-bold">Z {b.zScore >= 0 ? "+" : ""}{b.zScore.toFixed(2)}σ</span>
          {b.wallUsd > 0 && <>
            <span className="text-[#8b94a8]">Resting Wall</span>
            <span className="text-right text-amber-300 font-bold">{fmtUsd(b.wallUsd)}</span>
          </>}
          <span className="text-[#8b94a8]">Fills · Time</span>
          <span className="text-right text-[#cbd5e1]">{b.fillCount}× · {formatPopupUtc(b.tsSec)}</span>
          {b.venues.length > 0 && <>
            <span className="text-[#8b94a8]">Venues</span>
            <span className="text-right text-[#cbd5e1] truncate">{b.venues.join(", ")}</span>
          </>}
        </div>
      </div>
    );
  }
  if (!hoverWall.wall) return null;
  const w = hoverWall.wall;
  const atr = hoverWall.atr ?? null;
  const isShortWall = w.side === "short";
  return (
    <div
      style={{
        left: Math.max(8, Math.min((mainElRef.current?.clientWidth ?? 280) - 252, hoverWall.x + 16)),
        top: Math.max(12, Math.min((mainElRef.current?.clientHeight ?? 420) - (atr ? 186 : 110), hoverWall.y - 12)),
      }}
      className="pointer-events-none absolute z-30 w-64 p-2.5 rounded-lg bg-[#12161f]/95 border border-white/[0.12] shadow-2xl text-[11px] font-mono backdrop-blur-md space-y-1.5"
    >
      <div className="flex items-center justify-between font-bold pb-1 border-b border-white/[0.08]">
        <span className={isShortWall ? "tone-up" : "tone-down"}>
          {w.side.toUpperCase()} LIQ · {w.tier}
        </span>
        <span className="text-[#e2e8f0]">{fmtUsd(w.peak_usd)}</span>
      </div>
      <div className="grid grid-cols-2 gap-y-0.5 text-[10.5px] tab-num">
        <span className="text-[#8b94a8]">Level</span>
        <span className="text-right text-[#f1f3f8] font-semibold">{pfx}{fmtPx(w.price, priceStep, priceDecimals)}</span>
        <span className="text-[#8b94a8]">Distance</span>
        <span className="text-right text-[#cbd5e1]">{w.status} · {w.dist_pct.toFixed(2)}%</span>
        <span className="text-[#8b94a8]">Reaction</span>
        <span className="text-right text-[#cbd5e1]">{w.reaction || "—"} ({w.bounce_pct.toFixed(1)}%)</span>
      </div>
      {atr != null && atr > 0 && (
        <div className="pt-1 border-t border-white/[0.08] space-y-0.5 text-[10.5px] tab-num">
          <div className="flex items-center justify-between">
            <span className="text-[#8b94a8]">ATR(14) · {tf}</span>
            <span className="text-sky-300 font-semibold">{pfx}{fmtPx(atr, priceStep, priceDecimals)}</span>
          </div>
          <div className="flex items-center justify-between">
            <span className="text-[#8b94a8]">SL ±0.5 ATR</span>
            <span className="text-right">
              <span className={!isShortWall ? "text-[#00e5a8] font-bold" : "text-[#9db0d1]"}>
                {fmtPx(w.price - 0.5 * atr, priceStep, priceDecimals)}
              </span>
              <span className="text-[#64789c] mx-1">/</span>
              <span className={isShortWall ? "text-[#ff8aa6] font-bold" : "text-[#9db0d1]"}>
                {fmtPx(w.price + 0.5 * atr, priceStep, priceDecimals)}
              </span>
            </span>
          </div>
          <div className="flex items-center justify-between">
            <span className="text-[#8b94a8]">SL ±1.0 ATR</span>
            <span className="text-right">
              <span className={!isShortWall ? "text-[#00e5a8] font-bold" : "text-[#9db0d1]"}>
                {fmtPx(w.price - atr, priceStep, priceDecimals)}
              </span>
              <span className="text-[#64789c] mx-1">/</span>
              <span className={isShortWall ? "text-[#ff8aa6] font-bold" : "text-[#9db0d1]"}>
                {fmtPx(w.price + atr, priceStep, priceDecimals)}
              </span>
            </span>
          </div>
          <div className="flex items-center justify-between">
            <span className="text-[#8b94a8]">SL ±1.25 ATR</span>
            <span className="text-right">
              <span className={!isShortWall ? "text-[#00e5a8] font-bold" : "text-[#9db0d1]"}>
                {fmtPx(w.price - 1.25 * atr, priceStep, priceDecimals)}
              </span>
              <span className="text-[#64789c] mx-1">/</span>
              <span className={isShortWall ? "text-[#ff8aa6] font-bold" : "text-[#9db0d1]"}>
                {fmtPx(w.price + 1.25 * atr, priceStep, priceDecimals)}
              </span>
            </span>
          </div>
        </div>
      )}
    </div>
  );
});

const WorkspaceClockSlot = React.memo(function WorkspaceClockSlot({ slot }: { slot: ExternalSlot<number> }) {
  const nowTickMs = useSyncExternalStore(slot.sub, slot.get);
  const clock = new Date(nowTickMs).toISOString().slice(11, 19);
  return <span className="workspace-clock"><Clock size={12} />{clock} UTC</span>;
});

const HudSweepPills = React.memo(function HudSweepPills({
  tickSlot,
  sym,
  sweepTiming,
  sweepRadar,
  livePrice,
  sweepTimerMode,
  sweepAlertLeadMin,
  showSweepTimers,
  priceStep,
  priceDecimals,
  onSelectSymSweep,
  onOpenSweep,
}: {
  tickSlot: ExternalSlot<number>;
  sym: string;
  sweepTiming: any;
  sweepRadar: any;
  livePrice: number | null;
  sweepTimerMode: any;
  sweepAlertLeadMin: number;
  showSweepTimers: boolean;
  priceStep?: number;
  priceDecimals?: number;
  onSelectSymSweep: (targetSym: string) => void;
  onOpenSweep: () => void;
}) {
  const nowTickMs = useSyncExternalStore(tickSlot.sub, tickSlot.get);
  const hudSweepInfo = useMemo(() => {
    const st = sweepTiming;
    if (!st?.ok) return null;
    const candidates = [
      ...(st.short_walls_above || []).slice(0, 2),
      ...(st.long_walls_below || []).slice(0, 2),
    ];
    if (!candidates.length) return null;
    let best = candidates[0];
    let bestRem = computeLiveZoneCountdownSec(best, st.computed_at_ms, st.spot_price, livePrice, sweepTimerMode, nowTickMs);
    for (let i = 1; i < candidates.length; i++) {
      const r = computeLiveZoneCountdownSec(candidates[i], st.computed_at_ms, st.spot_price, livePrice, sweepTimerMode, nowTickMs);
      if (r < bestRem) {
        best = candidates[i];
        bestRem = r;
      }
    }
    return {
      zone: best,
      remSec: bestRem,
      cdStr: fmtReverseTimer(bestRem),
      p4: Math.round((best.sweep_prob["4h"] || 0) * 100),
    };
  }, [sweepTiming, livePrice, sweepTimerMode, nowTickMs]);

  const hudCrossAssetAlert = useMemo(() => {
    const items = sweepRadar?.items || [];
    let best: { sym: string; side: "short" | "long"; remSec: number; cdStr: string; price: number } | null = null;
    for (const item of items) {
      if (item.sym === sym) continue;
      const rem = computeLiveZoneCountdownSec(
        item.hottest_zone,
        item.computed_at_ms,
        item.spot_price,
        null,
        sweepTimerMode,
        nowTickMs,
      );
      if (rem <= sweepAlertLeadMin * 60 && (item.hottest_zone.sweep_prob["4h"] || 0) >= 0.25) {
        if (!best || rem < best.remSec) {
          best = {
            sym: item.sym,
            side: item.hottest_zone.side,
            remSec: rem,
            cdStr: fmtReverseTimer(rem),
            price: item.hottest_zone.wall_price,
          };
        }
      }
    }
    return best;
  }, [sweepRadar, sym, sweepTimerMode, sweepAlertLeadMin, nowTickMs]);

  return (
    <>
      {hudCrossAssetAlert && (
        <button
          id="hudCrossAssetAlertPill"
          onClick={() => onSelectSymSweep(hudCrossAssetAlert.sym)}
          className="inline-flex items-center gap-1 px-2 py-0.5 rounded border border-amber-400/60 bg-amber-500/25 text-amber-200 text-[10.5px] font-extrabold animate-pulse cursor-pointer"
          title={`Hands-Free Radar Alert: ${hudCrossAssetAlert.sym} ${hudCrossAssetAlert.side.toUpperCase()} sweep zone ${isFxSym(hudCrossAssetAlert.sym) ? "" : "$"}${fmtPx(hudCrossAssetAlert.price)} in ${hudCrossAssetAlert.cdStr} — Click to switch`}
        >
          <Bell className="w-3 h-3 text-amber-300" />
          <span>
            {hudCrossAssetAlert.sym} {hudCrossAssetAlert.side === "short" ? "↑" : "↓"} {hudCrossAssetAlert.cdStr}
          </span>
        </button>
      )}
      {hudSweepInfo && (
        <button
          id="hudSweepCountdownPill"
          onClick={() => {
            onOpenSweep();
            if (!showSweepTimers) useTerminalStore.getState().toggleFlag("showSweepTimers");
          }}
          className={`inline-flex items-center gap-1 px-2 py-0.5 rounded border text-[10.5px] font-bold transition cursor-pointer ${
            hudSweepInfo.remSec <= 1800
              ? "bg-amber-400/20 text-amber-200 border-amber-400/55 shadow-[0_0_10px_rgba(245,158,11,0.18)]"
              : hudSweepInfo.zone.side === "short"
                ? "bg-[#00e5a8]/15 text-[#00e5a8] border-[#00e5a8]/40"
                : "bg-[#ff3b6b]/15 text-[#ff8aa6] border-[#ff3b6b]/40"
          }`}
          title={`Next Predicted ${sym} Heatmap Sweep Zone (${isFxSym(sym) ? "" : "$"}${fmtPx(hudSweepInfo.zone.zone_low, priceStep, priceDecimals)}–${isFxSym(sym) ? "" : "$"}${fmtPx(hudSweepInfo.zone.zone_high, priceStep, priceDecimals)}) · Click to open Sweep Radar`}
        >
          <Clock className="w-3 h-3" />
          <span>
            {hudSweepInfo.zone.side === "short" ? "S↑" : "L↓"} {isFxSym(sym) ? "" : "$"}{fmtPx(hudSweepInfo.zone.wall_price, priceStep, priceDecimals)} · {hudSweepInfo.cdStr} ({hudSweepInfo.p4}%)
          </span>
        </button>
      )}
    </>
  );
});

export const App: React.FC = () => {
  const s = useTerminalStore(useShallow((state) => ({
    sym: state.sym, tf: state.tf, win: state.win, model: state.model, mode: state.mode, lens: state.lens, chartTheme: state.chartTheme, chartType: state.chartType, fpShowFooterStats: state.fpShowFooterStats,
    data: state.data, livePrice: state.livePrice, lastCandleOpen: state.lastCandleOpen,
    chartError: state.chartError, subMode: state.subMode, zenMode: state.zenMode, drawerOpen: state.drawerOpen,
    studioTab: state.studioTab, customHudText: state.customHudText,
    highlightedLevels: state.highlightedLevels, sweepTiming: state.sweepTiming, sweepTimerMode: state.sweepTimerMode,
    sweepRadar: state.sweepRadar, sweepAlertLeadMin: state.sweepAlertLeadMin,
    replayBarIdx: state.replayBarIdx, leftEdgePrompt: state.leftEdgePrompt, hitToasts: state.hitToasts,
    showSweepTimers: state.showSweepTimers, showSignals: state.showSignals, showVwap: state.showVwap,
    showTradeBubbles: state.showTradeBubbles,
    enabledSigTypes: state.enabledSigTypes, selectedSigIdx: state.selectedSigIdx,
    selectedTradeSpikeId: state.selectedTradeSpikeId, selectedTradeWatch: state.selectedTradeWatch,
    tradeSpikeSignals: state.tradeSpikeSignals, tradeSpikeAlerts: state.tradeSpikeAlerts,
    sigData: state.sigData, iceEvents: state.iceEvents, iceThreshUsd: state.iceThreshUsd, liveEngine: state.liveEngine,
    latestLiquidation: state.forcePrints[0],
    quanRegime: state.quantData?.regime?.label, setSym: state.setSym, setWin: state.setWin,
    whaleBookmapData: state.whaleBookmapData, bookmapShowBids: state.bookmapShowBids, bookmapShowAsks: state.bookmapShowAsks,
    bookmapShowTrades: state.bookmapShowTrades, bookmapShowCancelled: state.bookmapShowCancelled, bookmapMinUsd: state.bookmapMinUsd,
    setSideTab: state.setSideTab, setDrawer: state.setDrawer, setFilterState: state.setFilterState,
    toggleFlag: state.toggleFlag, clearLevelHighlights: state.clearLevelHighlights,
    dismissToast: state.dismissToast, dismissTradeSpikeAlert: state.dismissTradeSpikeAlert,
  })));
  const mainElRef = useRef<HTMLDivElement | null>(null);
  const subElRef = useRef<HTMLDivElement | null>(null);
  const wtElRef = useRef<HTMLDivElement | null>(null);
  const chartCtrlRef = useRef<ChartController | null>(null);

  const hoverWallSlot = useMemo(() => createExternalSlot<HoverWallState>({ wall: null, x: 0, y: 0 }), []);
  const hoverHudSlot = useMemo(() => createExternalSlot<HoverHudPayload | null>(null), []);
  const nowTickSlot = useMemo(() => createExternalSlot<number>(Date.now()), []);
  const [replayPlaying, setReplayPlaying] = useState(false);
  const [mobileFlowOpen, setMobileFlowOpen] = useState(false);
  const [candleCd, setCandleCd] = useState(() => formatCandleCountdown(s.tf));
  const [axisCdY, setAxisCdY] = useState<number | null>(null);
  const [axisW, setAxisW] = useState(84);
  const [dockWidthPx, setDockWidthPx] = useState<number>(() => {
    try { const n = Number(localStorage.getItem("dockWidthPx")); return Number.isFinite(n) && n >= 310 && n <= 560 ? n : 336; } catch { return 336; }
  });
  const [liqPaneH, setLiqPaneH] = useState<number>(() => {
    try { const n = Number(localStorage.getItem("liqPaneH")); return Number.isFinite(n) && n >= 48 && n <= 240 ? n : 78; } catch { return 78; }
  });
  const [wtPaneH, setWtPaneH] = useState<number>(() => {
    try { const n = Number(localStorage.getItem("wtPaneH")); return Number.isFinite(n) && n >= 44 && n <= 220 ? n : 68; } catch { return 68; }
  });

  const startDockResize = useCallback((ev: React.MouseEvent<HTMLDivElement>) => {
    ev.preventDefault();
    const startX = ev.clientX;
    const startW = dockWidthPx;
    const onMove = (me: MouseEvent) => {
      const next = Math.max(280, Math.min(540, Math.round(startW + (startX - me.clientX))));
      setDockWidthPx(next);
      requestAnimationFrame(() => chartCtrlRef.current?.resize());
    };
    const onUp = (ue: MouseEvent) => {
      const finalW = Math.max(280, Math.min(540, Math.round(startW + (startX - ue.clientX))));
      try { localStorage.setItem("dockWidthPx", String(finalW)); } catch {}
      window.removeEventListener("mousemove", onMove);
      window.removeEventListener("mouseup", onUp);
      requestAnimationFrame(() => chartCtrlRef.current?.resize());
    };
    window.addEventListener("mousemove", onMove);
    window.addEventListener("mouseup", onUp);
  }, [dockWidthPx]);

  const startPaneResize = useCallback((which: "liq" | "wt", ev: React.MouseEvent<HTMLDivElement>) => {
    ev.preventDefault();
    const startY = ev.clientY;
    const startH = which === "liq" ? liqPaneH : wtPaneH;
    const setter = which === "liq" ? setLiqPaneH : setWtPaneH;
    const storageKey = which === "liq" ? "liqPaneH" : "wtPaneH";
    const onMove = (me: MouseEvent) => {
      const next = Math.max(44, Math.min(220, Math.round(startH + (startY - me.clientY))));
      setter(next);
      requestAnimationFrame(() => chartCtrlRef.current?.resize());
    };
    const onUp = (ue: MouseEvent) => {
      const finalH = Math.max(44, Math.min(220, Math.round(startH + (startY - ue.clientY))));
      try { localStorage.setItem(storageKey, String(finalH)); } catch {}
      window.removeEventListener("mousemove", onMove);
      window.removeEventListener("mouseup", onUp);
      requestAnimationFrame(() => chartCtrlRef.current?.resize());
    };
    window.addEventListener("mousemove", onMove);
    window.addEventListener("mouseup", onUp);
  }, [liqPaneH, wtPaneH]);

  const showOrderFlow = useCallback(() => {
    const st = useTerminalStore.getState();
    if (st.zenMode) st.toggleFlag("zenMode");
    setMobileFlowOpen(true);
  }, []);
  const closeOrderFlow = useCallback(() => setMobileFlowOpen(false), []);
  const focusedTradeSpike = useRef<string | null>(null);
  const focusedTradeWatch = useRef<string | null>(null);
  const focusTradeSpike = useCallback((signal: TradeSpikeSignal, data: any) => {
    if (data?.sym !== signal.sym || data.tf !== "30m") return false;
    const candles = data.candles;
    if (!candles?.some((bar: { time: number }) => bar.time === signal.confirmBarAt)) return false;
    chartCtrlRef.current?.focusRange(
      Math.max(candles[0].time, signal.spikeAt - 16 * SPIKE_BAR_SECONDS),
      Math.min(candles[candles.length - 1].time, signal.confirmBarAt + 18 * SPIKE_BAR_SECONDS),
    );
    focusedTradeSpike.current = signal.id;
    return true;
  }, []);
  const focusTradeWatch = useCallback((watch: LiquidationSpike, data: any) => {
    if (data?.sym !== watch.sym || data.tf !== "30m") return false;
    const candles = data.candles;
    if (!candles?.some((bar: { time: number }) => bar.time === watch.spikeAt)) return false;
    chartCtrlRef.current?.focusRange(
      Math.max(candles[0].time, watch.spikeAt - 18 * SPIKE_BAR_SECONDS),
      candles[candles.length - 1].time,
    );
    focusedTradeWatch.current = `${watch.sym}:${watch.side}:${watch.spikeAt}`;
    return true;
  }, []);
  const inspectTradeSpike = useCallback((signal: TradeSpikeSignal) => {
    const state = useTerminalStore.getState();
    if (state.sym !== signal.sym) state.setSym(signal.sym);
    if (state.tf !== "30m") state.setTf("30m");
    const daysOld = Math.max(
      (Date.now() / 1000 - signal.confirmedAt) / 86_400,
      (Date.now() / 1000 - signal.spikeAt) / 86_400,
    );
    const needWin = daysOld < 6 ? "7d" : daysOld < 13 ? "14d" : daysOld < 29 ? "30d" : daysOld < 89 ? "90d" : "all";
    const ema233 = Number(signal.ema233 || 0) > 0
      ? Number(signal.ema233)
      : Number(state.tradeSpikeRegime?.[signal.sym]?.ema233 || 0);
    const emaHud = ema233 > 0 ? ` · 4H E233 ${fmtPx(ema233)}` : "";
    const { slAtrMult, tpRMult } = tradeSpikeBracketMultipliers(signal);
    const slSign = signal.side === "short" ? "+" : "−";
    const hud = `30M ${signal.setupTag ?? "Z2"} ${signal.side.toUpperCase()} · Entry ${fmtPx(signal.confirmClose)} · SL ${fmtPx(signal.sl)} (${slSign}${slAtrMult.toFixed(2)} ATR) · TP ${fmtPx(signal.tp2r)} (${tpRMult.toFixed(1)}R)${emaHud}`;
    useTerminalStore.setState({ selectedTradeSpikeId: signal.id, selectedTradeWatch: null, replayBarIdx: -1, customHudText: hud });
    focusedTradeSpike.current = null;
    const after = useTerminalStore.getState();
    if (!focusTradeSpike(signal, after.data) && after.win !== needWin) {
      after.setWin(needWin);
    }
    closeOrderFlow();
  }, [closeOrderFlow, focusTradeSpike]);
  const inspectTradeWatch = useCallback((watch: LiquidationSpike) => {
    const state = useTerminalStore.getState();
    if (state.sym !== watch.sym) state.setSym(watch.sym);
    if (state.tf !== "30m") state.setTf("30m");
    const brkLevel = watch.side === "long" ? watch.spikeHigh : watch.spikeLow;
    const metric = watch.setupTag === "SQZ"
      ? (watch.atrp != null ? ` · ATR percentile ${(watch.atrp * 100).toFixed(0)}%` : "")
      : (Number.isFinite(watch.zScore) ? ` · Liq Z ${watch.zScore!.toFixed(2)}σ` : "");
    const { slAtrMult, tpRMult } = tradeSpikeBracketMultipliers(watch);
    const slSign = watch.side === "short" ? "+" : "−";
    const slTxt = watch.estSl ? ` · Est SL ${fmtPx(watch.estSl)} (${slSign}${slAtrMult.toFixed(2)} ATR)` : "";
    const hud = `WAIT 30M ${watch.setupTag ?? "Z2"} · ${watch.sym} ${watch.side.toUpperCase()} · ${watch.side === "short" ? "Close <" : "Close >"} ${fmtPx(brkLevel)}${metric}${slTxt} · Est TP ${tpRMult.toFixed(1)}R`;
    useTerminalStore.setState({ selectedTradeSpikeId: null, selectedTradeWatch: watch, replayBarIdx: -1, customHudText: hud });
    focusedTradeWatch.current = null;
    const after = useTerminalStore.getState();
    if (!focusTradeWatch(watch, after.data) && after.win !== "14d") {
      after.setWin("14d");
    }
    closeOrderFlow();
  }, [closeOrderFlow, focusTradeWatch]);
  const inspectBosWatch = useCallback((watch: ActiveBosWatch) => {
    const state = useTerminalStore.getState();
    const isKiss = watch.t === "krj";
    const isOfb = watch.t === "ofb";
    const bosTf = watch.tf || (watch.setupMode === "KISS_1H" || watch.setupMode === "OFB_DON48_1H" || watch.setupMode === "TREND_LIQ_1H" ? "1h" : "15m");
    const bosSym = watch.sym || state.sym;
    if (state.sym !== bosSym) state.setSym(bosSym);
    if (state.tf !== bosTf) state.setTf(bosTf);
    const sideLbl = watch.side === "buy" ? "LONG" : "SHORT";
    const modeLbl = watch.setupMode === "OFB_DON48_1H"
      ? "1H OFB"
      : watch.setupMode === "TREND_LIQ_1H"
        ? "1H LIQ BOS"
        : watch.setupMode === "COUNTER_1H"
          ? "1H COUNTER"
          : watch.setupMode === "KISS_1H"
            ? "1H KISS"
            : watch.setupMode === "KISS_15M"
              ? "15M KISS"
              : (watch.setupMode === "LQR_RECLAIM_15M" || watch.setupMode === "RECLAIM")
                ? "15M RECLAIM"
                : watch.setupMode === "TREND_SQZ_15M"
                  ? "15M SQZ"
                  : watch.setupMode === "TREND_PB_15M"
                    ? "15M PB"
                    : "15M TREND";
    const leftLbl = (isKiss || isOfb) ? `${watch.barsRemaining}m left` : `${watch.barsRemaining} bars left`;
    const hud = `${isKiss ? "KISS WATCH" : isOfb ? "OFB WATCH" : watch.t === "lqr" ? "LQR WATCH" : "BOS WATCH"}: ${bosSym} ${sideLbl} · ${modeLbl} · ${watch.grade} · Close ${watch.side === "buy" ? ">" : "<"} ${fmtPx(watch.watchLevel)} · ${leftLbl}`;
    useTerminalStore.setState({ selectedTradeSpikeId: null, selectedTradeWatch: null, replayBarIdx: -1, customHudText: hud });
    const after = useTerminalStore.getState();
    const candles = after.data?.candles || [];
    if (candles.length) {
      chartCtrlRef.current?.focusRange(
        Math.max(candles[0].time, watch.spikeTs - 26 * 3600),
        Math.min(candles[candles.length - 1].time, watch.spikeTs + 26 * 3600),
      );
    }
    closeOrderFlow();
  }, [closeOrderFlow]);
  const inspectBosSignal = useCallback((sig: FpSignal) => {
    const state = useTerminalStore.getState();
    const bosTf = sig.signalTf || "15m";
    const bosSym = (sig as FpSignal & { sym?: string }).sym || state.sym;
    if (state.sym !== bosSym) state.setSym(bosSym);
    if (state.tf !== bosTf) state.setTf(bosTf);
    const daysOld = (Date.now() / 1000 - (sig.causalConfirmTs || sig.ts)) / 86_400;
    const needWin = daysOld < 6 ? "7d" : daysOld < 29 ? "30d" : daysOld < 89 ? "90d" : "all";
    const sideLbl = sig.side === "buy" ? "LONG" : "SHORT";
    const modeLbl = sig.setupMode === "OFB_DON48_1H"
      ? "1H OFB"
      : sig.setupMode === "TREND_LIQ_1H"
        ? "1H LIQ BOS"
        : sig.setupMode === "COUNTER_1H"
          ? "1H COUNTER"
          : sig.setupMode === "KISS_1H"
            ? "1H KISS"
            : sig.setupMode === "KISS_15M"
              ? "15M KISS"
              : (sig.setupMode === "LQR_RECLAIM_15M" || sig.setupMode === "RECLAIM")
                ? "15M RECLAIM"
                : "15M TREND";
    const planTag = (sig.t === "krj" || sig.t === "ofb") ? `Trail ${sig.trailRule || "ATR Chand"}` : `2R ${fmtPx(sig.tp2r)}`;
    const hud = `${sig.t === "krj" ? "KISS REJECT" : sig.t === "ofb" ? "OFB BREAKOUT" : sig.t === "lqr" ? "LQR RECLAIM" : "BOS CONFIRM"}: ${bosSym} ${sideLbl} · ${modeLbl} · ${sig.grade || "B"} · Entry ${fmtPx(sig.retestEntry)} · ${planTag}`;
    useTerminalStore.setState({ selectedTradeSpikeId: null, selectedTradeWatch: null, replayBarIdx: -1, customHudText: hud });
    const after = useTerminalStore.getState();
    const candles = after.data?.candles || [];
    const focusTs = sig.causalConfirmTs || sig.ts;
    if (candles.length) {
      chartCtrlRef.current?.focusRange(
        Math.max(candles[0].time, focusTs - 26 * 3600),
        Math.min(candles[candles.length - 1].time, focusTs + 26 * 3600),
      );
    }
    if (after.win !== needWin) after.setWin(needWin);
    closeOrderFlow();
  }, [closeOrderFlow]);

  useEffect(() => monitorTradeSpikes(), []);
  useEffect(() => {
    if (!s.selectedTradeSpikeId || focusedTradeSpike.current === s.selectedTradeSpikeId) return;
    const signal = s.tradeSpikeSignals.find((row) => row.id === s.selectedTradeSpikeId);
    if (!signal || s.data?.sym !== signal.sym || s.data?.tf !== "30m") return;
    if (!focusTradeSpike(signal, s.data)) {
      const nextWin = s.win === "7d" ? "14d" : s.win === "14d" ? "30d" : s.win === "30d" ? "90d" : s.win === "90d" ? "all" : null;
      if (nextWin) s.setWin(nextWin);
    }
  }, [s.selectedTradeSpikeId, s.tradeSpikeSignals, s.data, s.win, focusTradeSpike]);
  useEffect(() => {
    const watch = s.selectedTradeWatch;
    if (!watch) return;
    const wk = `${watch.sym}:${watch.side}:${watch.spikeAt}`;
    if (focusedTradeWatch.current === wk) return;
    if (s.data?.sym === watch.sym && s.data?.tf === "30m") {
      focusTradeWatch(watch, s.data);
    }
  }, [s.selectedTradeWatch, s.data, focusTradeWatch]);
  useEffect(() => {
    if (!s.tradeSpikeAlerts.length && !s.hitToasts.length) return;
    const id = window.setInterval(() => {
      const nowMs = Date.now();
      const nowSec = Math.floor(nowMs / 1000);
      const cur = useTerminalStore.getState();
      for (const alert of cur.tradeSpikeAlerts) {
        if (nowSec - alert.seenAt >= 20) {
          cur.dismissTradeSpikeAlert(alert.signal.id);
        }
      }
      for (const toast of cur.hitToasts) {
        const tailTs = Number(toast.id.split(":").pop() || 0);
        if (tailTs > 1_600_000_000_000 && nowMs - tailTs >= 12000) {
          cur.dismissToast(toast.id);
        }
      }
    }, 3000);
    return () => window.clearInterval(id);
  }, [s.tradeSpikeAlerts.length, s.hitToasts.length]);

  const syncAxisCdPos = () => {
    const ctrl = chartCtrlRef.current;
    const lp = useTerminalStore.getState().livePrice;
    if (!ctrl || lp == null) {
      setAxisCdY((prev) => (prev === null ? prev : null));
      return;
    }
    const y = ctrl.getPriceY(lp);
    const maxH = mainElRef.current?.clientHeight || 400;
    if (y === null || y < 12 || y > maxH - 28) {
      setAxisCdY((prev) => (prev === null ? prev : null));
    } else {
      const yr = Math.round(y);
      const pw = ctrl.getPriceScaleWidth();
      setAxisCdY((prev) => (prev === yr ? prev : yr));
      setAxisW((prev) => (prev === pw ? prev : pw));
    }
  };

  // Mount LightWeightCharts engine + sub-second live API timers
  useEffect(() => {
    if (!mainElRef.current || !subElRef.current || !wtElRef.current) return;
    const ctrl = mountLegendCharts(
      mainElRef.current,
      subElRef.current,
      wtElRef.current,
      hoverWallSlot.set,
      hoverHudSlot.set,
    );
    chartCtrlRef.current = ctrl;

    const isHidden = () => typeof document !== "undefined" && document.visibilityState === "hidden";
    let lastLiveStatsAt = 0;
    const flowTimer = window.setInterval(() => {
      if (isHidden()) return;
      const cur = useTerminalStore.getState();
      if (cur.syncing) return;
      loadLiqTape();
      if (cur.sideTab === "ice" || cur.showIcebergs) loadIcebergs();
      if (cur.sideTab === "dom") {
        loadDomSnapshot();
      }
      if (cur.sideTab === "dom" || cur.showTradeBubbles) {
        loadDeepTrades();
      }
    }, 3000);
    const whalesTimer = window.setInterval(() => {
      if (isHidden()) return;
      const cur = useTerminalStore.getState();
      if (cur.syncing) return;
      if (cur.sideTab === "whales" || cur.showWhaleOrders) {
        loadWhales();
        if (cur.whalesView === "entity_flow" && !cur.entityFlowLoading) void loadEntityFlow(true);
      }
      if (cur.showTradeBubbles || cur.chartType === "bookmap" || cur.sideTab === "whales" || cur.showWhaleOrders) {
        void loadWhaleBookmap(true);
      }
      if (cur.sideTab === "stops") loadLadders();
    }, 15000);
    const quantTimer = window.setInterval(() => {
      if (isHidden() || useTerminalStore.getState().syncing) return;
      void loadQuantTelemetry();
    }, 20000);
    const statsTimer = window.setInterval(() => {
      if (isHidden()) return;
      const cur = useTerminalStore.getState();
      if (cur.syncing) return;
      const minGapMs = cur.wsStatus === "WS LIVE" && !isFxSym(cur.sym) ? 2500 : 1000;
      const now = Date.now();
      if (now - lastLiveStatsAt < minGapMs) return;
      lastLiveStatsAt = now;
      void refreshLiveStats();
    }, 1000);
    const chartBgTimer = window.setInterval(() => {
      if (isHidden()) return;
      const cur = useTerminalStore.getState();
      if (!cur.syncing && cur.replayBarIdx < 0) {
        loadChart(false, true);
        void retryDegradedWave2(getApiIssues());
      }
    }, 20000);
    let lastEnginePollMs = 0;
    const engineTimer = window.setInterval(() => {
      if (isHidden()) return;
      const cur = useTerminalStore.getState();
      const leObj = cur.liveEngine;
      const fastLive = Boolean(leObj?.execution_enabled) || (Array.isArray(leObj?.open_positions) && leObj.open_positions.length > 0);
      const minGap = fastLive ? 4000 : 12000;
      const nowMs = Date.now();
      if (nowMs - lastEnginePollMs < minGap) return;
      lastEnginePollMs = nowMs;
      void loadLiveEngine();
    }, 2000);
    let lastDryTickPollMs = 0;
    const dryTickTimer = window.setInterval(() => {
      if (isHidden()) return;
      const cur = useTerminalStore.getState();
      const pnl = cur.liveEngine?.pnl_summary;
      const hasOpenDry = Number(pnl?.dry_open || 0) + Number(pnl?.dry_pending || 0) > 0 || (cur.dryPnlTick?.trades?.length || 0) > 0;
      const hasLiveMt5 = (cur.liveEngine?.open_positions?.length || 0) > 0 || Boolean(cur.liveEngine?.mt5_status?.account_match);
      const minGap = (!cur.dryPnlTick || hasOpenDry || hasLiveMt5) ? 2000 : 15000;
      const nowMs = Date.now();
      if (nowMs - lastDryTickPollMs < minGap) return;
      lastDryTickPollMs = nowMs;
      void loadDryTick();
    }, 1000);
    const sweepTimer = window.setInterval(() => {
      if (isHidden()) return;
      const cur = useTerminalStore.getState();
      if (!cur.syncing && cur.replayBarIdx < 0) void loadSweepTiming();
    }, 20000);
    const radarTimer = window.setInterval(() => {
      if (isHidden() || useTerminalStore.getState().syncing) return;
      void loadSweepRadar();
    }, 45000);
    let lastTimerRedrawMs = 0;
    const uiTickTimer = window.setInterval(() => {
      if (isHidden()) return;
      const nowMs = Date.now();
      const cur = useTerminalStore.getState();
      const nextCd = formatCandleCountdown(cur.tf, nowMs);
      setCandleCd((prev) => (prev === nextCd ? prev : nextCd));
      syncAxisCdPos();
      evaluateSweepZoneAlerts(nowMs);
      if (cur.sweepTiming?.ok || cur.sweepRadar?.items?.length) {
        nowTickSlot.set(nowMs);
      }
      if (cur.showSweepTimers && cur.sweepTiming?.ok && cur.replayBarIdx < 0 && nowMs - lastTimerRedrawMs >= 3000) {
        lastTimerRedrawMs = nowMs;
        ctrl.redraw();
      }
    }, 1000);

    return () => {
      window.clearInterval(flowTimer);
      window.clearInterval(whalesTimer);
      window.clearInterval(quantTimer);
      window.clearInterval(statsTimer);
      window.clearInterval(chartBgTimer);
      window.clearInterval(engineTimer);
      window.clearInterval(dryTickTimer);
      window.clearInterval(sweepTimer);
      window.clearInterval(radarTimer);
      window.clearInterval(uiTickTimer);
      disconnectAllWs();
      ctrl.destroy();
      chartCtrlRef.current = null;
    };
  }, []);

  useEffect(() => {
    setCandleCd(formatCandleCountdown(s.tf));
    syncAxisCdPos();
  }, [s.livePrice, s.tf, s.data]);

  // Reload full pipeline whenever core query params change
  useEffect(() => {
    loadAll(true);
  }, [s.sym, s.tf, s.win, s.model, s.mode]);

  // Replay playback loop
  useEffect(() => {
    if (!replayPlaying || s.replayBarIdx < 0) return;
    const id = window.setInterval(() => {
      const cur = useTerminalStore.getState();
      const total = cur.data?.candles?.length || 0;
      if (total <= 1) {
        setReplayPlaying(false);
        return;
      }
      const next = Math.min(total - 1, cur.replayBarIdx + 1);
      useTerminalStore.setState({ replayBarIdx: next });
      if (next >= total - 1) setReplayPlaying(false);
    }, 320);
    return () => window.clearInterval(id);
  }, [replayPlaying, s.replayBarIdx < 0]);

  useEffect(() => {
    if (s.replayBarIdx < 0) setReplayPlaying(false);
  }, [s.replayBarIdx]);

  // Global keyboard shortcuts
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const st = useTerminalStore.getState();
      if (e.defaultPrevented || st.commandOpen || e.metaKey || e.ctrlKey || e.altKey) return;
      if (e.key === "Escape") {
        if (st.zenMode) st.toggleFlag("zenMode");
        setMobileFlowOpen(false);
        return;
      }
      const target = e.target as HTMLElement | null;
      if (target?.closest("input, textarea, select, [contenteditable=true], .settings-popover")) return;
      if (e.key === " " && target?.closest("button, summary, a")) return;
      const total = st.data?.candles?.length || 0;
      switch (e.key.toLowerCase()) {
        case "arrowleft":
          if (total > 0) {
            e.preventDefault();
            const cur = st.replayBarIdx < 0 ? total - 1 : st.replayBarIdx;
            useTerminalStore.setState({ replayBarIdx: Math.max(0, cur - 1) });
          }
          break;
        case "arrowright":
          if (total > 0) {
            e.preventDefault();
            if (st.replayBarIdx >= 0) {
              const next = st.replayBarIdx + 1;
              useTerminalStore.setState({ replayBarIdx: next >= total - 1 ? -1 : next });
            }
          }
          break;
        case " ":
          if (total > 1) {
            e.preventDefault();
            if (st.replayBarIdx < 0 || st.replayBarIdx >= total - 1) {
              useTerminalStore.setState({ replayBarIdx: Math.max(0, total - 25) });
            }
            setReplayPlaying((p) => !p);
          }
          break;
        case "e": st.toggleFlag("showEmaRibbon"); break;
        case "v": st.toggleFlag("showVwap"); break;
        case "g": st.toggleFlag("showGex"); break;
        case "k": st.toggleFlag("showKeyLevels"); break;
        case "p": st.toggleFlag("showProfile"); break;
        case "s": st.toggleFlag("showSignals"); break;
        case "i": st.toggleFlag("showIcebergs"); break;
        case "t": st.toggleFlag("showSweepTimers"); break;
        case "z": st.toggleFlag("zenMode"); break;
        case "f": {
          const nxt = st.chartType === "footprint" ? "candles" : "footprint";
          st.setChartType(nxt);
          if (nxt !== "candles") loadFootprintBars();
          break;
        }
        case "a": {
          const next = !st.soundAlertsOn;
          localStorage.setItem("soundAlertsOn", next ? "1" : "0");
          st.setFilterState({ soundAlertsOn: next });
          break;
        }
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  const defaultHudSummary = useMemo(() => {
    const d = s.data;
    if (!d?.candles?.length) return `${s.sym} · ${s.tf} · Model ${s.model}`;
    const last = d.candles[d.candles.length - 1];
    const dec = d.priceDecimals;
    const step = d.priceStep;
    const mShort = (d.walls || []).filter((w: any) => w.side === "short" && w.status === "ACTIVE").sort((a: any, b: any) => b.peak_usd - a.peak_usd)[0];
    const mLong = (d.walls || []).filter((w: any) => w.side === "long" && w.status === "ACTIVE").sort((a: any, b: any) => b.peak_usd - a.peak_usd)[0];
    const parts = [
      `${s.sym} ${s.tf.toUpperCase()} M${s.model}`,
      `Close ${fmtPx(last.close, step, dec)}`,
    ];
    if (mShort) parts.push(`MaxS ${fmtPx(mShort.price, step, dec)} (${fmtUsd(mShort.peak_usd)})`);
    if (mLong) parts.push(`MaxL ${fmtPx(mLong.price, step, dec)} (${fmtUsd(mLong.peak_usd)})`);
    return parts.join(" · ");
  }, [s.data, s.sym, s.tf, s.model]);

  const candlesLen = s.data?.candles?.length || 0;
  const replayActive = s.replayBarIdx >= 0;
  const bosPlan = displayedBosPlan(s);
  const legacyFxPlan = isFxSym(s.sym) && bosPlan?.liqSource !== "fx_stop_pool_estimate";
  const planPx = (price?: number) => fmtPx(price, s.data?.priceStep, s.data?.priceDecimals);

  return (
    <div className={`terminal-shell ${s.zenMode ? "is-focused" : ""}`} data-theme={s.chartTheme}>
      {!s.zenMode && <><WorkspaceHeader /><TopCardsDock /></>}
      <ChartToolbar chartCtrl={chartCtrlRef} onShowFlow={showOrderFlow} />
      <div
        className={`workspace-grid ${mobileFlowOpen ? "mobile-flow-open" : ""}`}
        style={!s.zenMode ? ({ "--dock-w": `${dockWidthPx}px` } as React.CSSProperties) : undefined}
      >
        <main className="chart-panel" aria-label="Market chart workspace">
          <ApiHealthBanner />
          <div className="chart-body">
            {!s.zenMode && <LeftToolRail chartCtrl={chartCtrlRef} />}
            <div className="chart-stack">
          <div className="chart-hud">
            <div className="chart-readout">
              <HoverReadoutSlot slot={hoverHudSlot} fallback={s.customHudText || defaultHudSummary} />
              {s.highlightedLevels.length > 0 && (
                <button
                  onClick={() => { s.clearLevelHighlights(); chartCtrlRef.current?.redraw(); }}
                  className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded bg-amber-400/15 text-amber-300 border border-amber-400/35 text-[10.5px] font-bold shrink-0"
                >
                  <span>Clear Pin</span>
                  <X className="w-2.5 h-2.5" />
                </button>
              )}
            </div>

            <div className="hud-actions">
              <HudSweepPills
                tickSlot={nowTickSlot}
                sym={s.sym}
                sweepTiming={s.sweepTiming}
                sweepRadar={s.sweepRadar}
                livePrice={s.livePrice}
                sweepTimerMode={s.sweepTimerMode}
                sweepAlertLeadMin={s.sweepAlertLeadMin}
                showSweepTimers={s.showSweepTimers}
                priceStep={s.data?.priceStep}
                priceDecimals={s.data?.priceDecimals}
                onSelectSymSweep={(targetSym) => {
                  s.setSym(targetSym);
                  s.setSideTab("sweep");
                  showOrderFlow();
                }}
                onOpenSweep={() => {
                  s.setSideTab("sweep");
                  showOrderFlow();
                }}
              />

              {replayActive && <>
                <span className="replay-count">{s.replayBarIdx + 1}/{candlesLen}</span>
                <button className="hud-button" aria-label={replayPlaying ? "Pause replay" : "Play replay"}
                  title={replayPlaying ? "Pause replay" : "Play replay"}
                  disabled={!replayPlaying && s.replayBarIdx >= candlesLen - 1}
                  onClick={() => setReplayPlaying((value) => !value)}>
                  {replayPlaying ? <Pause size={12} /> : <Play size={12} />}
                </button>
                <button className="hud-button" aria-label="Step replay forward" title="Step replay forward"
                  disabled={s.replayBarIdx >= candlesLen - 1}
                  onClick={() => {
                    setReplayPlaying(false);
                    useTerminalStore.setState({ replayBarIdx: Math.min(candlesLen - 1, s.replayBarIdx + 1) });
                  }}><SkipForward size={12} /></button>
              </>}
            </div>
          </div>

          {bosPlan && (
            <details className="bos-plan" key={`${s.sym}:${bosPlan.ts}:${bosPlan.side}`}>
              <summary aria-label="Break of structure setup details">
                <span className={`bos-grade ${legacyFxPlan ? "tone-warm" : bosPlan.side === "buy" ? "tone-up" : "tone-down"}`}>{bosPlan.grade} {bosPlan.side === "buy" ? "Long" : "Short"}</span>
                <strong>{(bosPlan.signalTf || s.tf).toUpperCase()} {bosPlan.t === "krj" ? "KISS" : bosPlan.t === "ofb" ? "OFB" : bosPlan.t === "lqr" ? "LQR" : "BOS"}</strong>
                {legacyFxPlan && bosPlan.t !== "krj" && bosPlan.t !== "ofb" && <span className="tone-warm">Legacy FX estimate</span>}
                <span className="bos-level">{bosPlan.t === "krj" || bosPlan.t === "ofb" ? "Entry" : "Retest"} <b>{planPx(bosPlan.retestEntry)}</b></span>
                <span className="bos-level">Stop <b className="tone-down">{planPx(bosPlan.sl)}</b></span>
                <span className="bos-level">{bosPlan.t === "krj" || bosPlan.t === "ofb" ? "Trail" : "2R"} <b className="tone-up">{bosPlan.t === "krj" || bosPlan.t === "ofb" ? (bosPlan.trailRule || "ATR Chand") : planPx(bosPlan.tp2r)}</b></span>
                <span className="bos-open-label">Details</span>
              </summary>
              <div className="bos-plan-details">
                <span>
                  {bosPlan.setupMode === "OFB_DON48_1H"
                    ? `48H Donchian Orderflow Breakout (${(bosPlan.linesHit || []).join("+") || "1H_E89/233"})`
                    : bosPlan.setupMode === "TREND_LIQ_1H"
                      ? "1H EMA89/233 Liq BOS"
                      : bosPlan.setupMode === "COUNTER_1H"
                        ? "Counter-trend reversal"
                        : bosPlan.setupMode === "KISS_1H" || bosPlan.setupMode === "KISS_15M"
                          ? `VWAP/EMA Kiss & Reject (${(bosPlan.linesHit || []).join("+") || "EMA"})`
                          : bosPlan.setupMode === "RECLAIM" || bosPlan.setupMode === "LQR_RECLAIM_15M"
                            ? "Liq Spike Reclaim (LQR)"
                            : bosPlan.setupMode === "TREND_PB_15M"
                              ? "Trend pullback"
                              : "Trend squeeze"}
                </span>
                {(bosPlan.t === "krj" || bosPlan.t === "ofb") && bosPlan.volRatio != null && <span>{bosPlan.rsi14 != null ? <>RSI(14) <b>{bosPlan.rsi14.toFixed(1)}</b> · </> : null}Vol <b>{bosPlan.volRatio}x</b></span>}
                {bosPlan.vwapZ != null && <span>VWAP stretch <b>{bosPlan.vwapZ.toFixed(2)}σ</b></span>}
                {bosPlan.liqZ != null && <span>Liquidity score <b>{bosPlan.liqZ.toFixed(2)}</b></span>}
                <span>{bosPlan.t === "krj" ? "BE @ 1R -> 2.5x ATR Chandelier" : bosPlan.t === "ofb" ? "5.5x 1H ATR Chandelier Runner" : legacyFxPlan ? "Historical heatmap input" : isFxSym(s.sym) ? "FX stop-pool estimate" : "Liquidation estimate"}</span>
                <span>Confirmed {new Date(bosConfirmedAt(bosPlan, (s.data?.barMinutes || 15) * 60) * 1000).toISOString().slice(11, 16)} UTC</span>
                <span>Retest fill unverified</span>
              </div>
            </details>
          )}

          {/* Primary Chart Viewport */}
          <div className="chart-viewport">
            <div ref={mainElRef} className="w-full h-full" />
            {s.chartType === "bookmap" && (
              <div
                id="bookmapOverlayBar"
                className="absolute top-2 left-2 z-20 flex flex-wrap items-center gap-1 px-2 py-1 rounded-lg bg-[#090d16]/90 border border-sky-400/25 backdrop-blur text-[10px] font-mono shadow-lg"
              >
                <span className="font-bold text-amber-300 mr-1">BOOKMAP</span>
                <button
                  type="button"
                  onClick={() => s.setFilterState({ bookmapShowBids: !s.bookmapShowBids })}
                  className={`px-1.5 py-0.5 rounded border transition ${
                    s.bookmapShowBids
                      ? "bg-[#00e5a8]/20 text-[#00e5a8] border-[#00e5a8]/45"
                      : "bg-white/5 text-[#64789c] border-white/10"
                  }`}
                >
                  Bid walls
                </button>
                <button
                  type="button"
                  onClick={() => s.setFilterState({ bookmapShowAsks: !s.bookmapShowAsks })}
                  className={`px-1.5 py-0.5 rounded border transition ${
                    s.bookmapShowAsks
                      ? "bg-[#ff4d6d]/20 text-[#ff8aa6] border-[#ff4d6d]/45"
                      : "bg-white/5 text-[#64789c] border-white/10"
                  }`}
                >
                  Ask walls
                </button>
                <button
                  type="button"
                  onClick={() => s.toggleFlag("showTradeBubbles")}
                  className={`px-1.5 py-0.5 rounded border transition ${
                    s.showTradeBubbles
                      ? "bg-sky-500/20 text-sky-200 border-sky-400/45"
                      : "bg-white/5 text-[#64789c] border-white/10"
                  }`}
                >
                  Large trades
                </button>
                <button
                  type="button"
                  onClick={() => s.setFilterState({ bookmapShowCancelled: !s.bookmapShowCancelled })}
                  className={`px-1.5 py-0.5 rounded border transition ${
                    s.bookmapShowCancelled
                      ? "bg-violet-500/20 text-violet-200 border-violet-400/45"
                      : "bg-white/5 text-[#64789c] border-white/10"
                  }`}
                >
                  History
                </button>
                <select
                  aria-label="Bookmap chart threshold"
                  value={s.bookmapMinUsd}
                  onChange={(e) => {
                    const val = Number(e.target.value);
                    try { localStorage.setItem("bookmapMinUsd", String(val)); } catch {}
                    s.setFilterState({ bookmapMinUsd: val });
                    window.setTimeout(() => void loadWhaleBookmap(true), 10);
                  }}
                  className="h-5 px-1 rounded bg-[#060913] border border-white/15 text-[#eef4ff] text-[9.5px]"
                >
                  {[25_000, 50_000, 100_000, 250_000, 500_000, 1_000_000, 2_000_000, 5_000_000].map((v) => (
                    <option key={v} value={v}>&ge;{fmtUsd(v)}</option>
                  ))}
                </select>
                {([500_000, 1_000_000, 2_000_000, 5_000_000] as const).map((preset) => (
                  <button
                    key={preset}
                    type="button"
                    onClick={() => {
                      try { localStorage.setItem("bookmapMinUsd", String(preset)); } catch {}
                      s.setFilterState({ bookmapMinUsd: preset });
                      window.setTimeout(() => void loadWhaleBookmap(true), 10);
                    }}
                    className={`px-1.5 py-0.5 rounded border text-[9px] transition ${
                      s.bookmapMinUsd === preset
                        ? "bg-teal-400/25 text-teal-200 border-teal-400/50 font-bold"
                        : "bg-white/5 text-[#9db0d1] border-white/10 hover:text-white"
                    }`}
                  >
                    &ge;{fmtUsd(preset)}
                  </button>
                ))}
                {s.whaleBookmapData?.supported && (
                  <span className="text-[#9db0d1] pl-1 border-l border-white/10">
                    Imb{" "}
                    <b className="text-[#00e5a8]">{s.whaleBookmapData.imbalance.bidPct.toFixed(0)}</b>:
                    <b className="text-[#ff8aa6]">{s.whaleBookmapData.imbalance.askPct.toFixed(0)}</b>
                    {" · "}Open <b>{s.whaleBookmapData.openWalls.filter((w) => (w.remainingUsd || w.usd || 0) >= s.bookmapMinUsd).length}</b>
                  </span>
                )}
              </div>
            )}
            {!candlesLen && (
              <div className="chart-empty" role="status">
                <Activity size={25} aria-hidden="true" />
                <strong>{s.chartError ? "Chart unavailable" : "Loading chart"}</strong>
                <span>{s.chartError || `Fetching candles and liquidation levels for ${s.sym}…`}</span>
                {s.chartError && <button className="shell-button" onClick={() => void loadAll(true)}>Retry chart</button>}
              </div>
            )}
            {candlesLen > 0 && s.data?.stale && !s.chartError && (
              <div className="chart-refresh-error" role="status">Cached chart · upstream refresh unavailable{Number.isFinite(s.data.staleAgeSec) ? ` · ${Math.round(s.data.staleAgeSec)}s since fetch` : ""}</div>
            )}
            {candlesLen > 0 && s.chartError && (
              <div className="chart-refresh-error" role="status">Chart refresh failed · {s.chartError}</div>
            )}

            {/* TradingView / CoinGlass Legend-style Candle Close Countdown */}
            {axisCdY !== null && s.livePrice != null && s.replayBarIdx < 0 && (
              <div
                id="axisCandleCountdown"
                style={{
                  top: Math.round(axisCdY + 9),
                  right: 2,
                  width: Math.max(66, axisW - 5),
                  backgroundColor: (s.livePrice ?? 0) >= (s.lastCandleOpen ?? s.livePrice ?? 0) ? "var(--up)" : "var(--down)",
                  color: s.chartTheme === "legend" && (s.livePrice ?? 0) >= (s.lastCandleOpen ?? s.livePrice ?? 0) ? "#0b0b0d" : "#ffffff",
                }}
                className="pointer-events-none absolute z-20 h-[16px] rounded-b-[4px] flex items-center justify-center font-mono text-[10.5px] font-extrabold tab-num tracking-tight shadow-md border-t border-black/25"
                title="Time remaining to close the current candle"
              >
                {candleCd}
              </div>
            )}

            {/* CoinGlass Legend-style Floating Bottom-Center Zoom & Pan Pill */}
            {candlesLen > 0 && (
              <div id="chartZoomOverlay" className={`chart-zoom-pill ${(s.chartType === "footprint" || s.chartType === "fp_liq") && s.fpShowFooterStats ? "with-fp-footer" : ""}`} aria-label="Chart zoom controls">
                <button type="button" onClick={() => chartCtrlRef.current?.panStep(-12)} title="Pan left" aria-label="Pan left">
                  <ChevronLeft size={13} />
                </button>
                <button type="button" onClick={() => chartCtrlRef.current?.zoomStep(1.32)} title="Zoom out" aria-label="Zoom out">
                  <ZoomOut size={13} />
                </button>
                <button type="button" onClick={() => chartCtrlRef.current?.zoomStep(0.75)} title="Zoom in (Footprint detail)" aria-label="Zoom in">
                  <ZoomIn size={13} />
                </button>
                <button type="button" onClick={() => chartCtrlRef.current?.panStep(12)} title="Pan right" aria-label="Pan right">
                  <ChevronRight size={13} />
                </button>
                <button type="button" onClick={() => chartCtrlRef.current?.resetAllScales(true)} title="Reset scale & fit" aria-label="Fit chart">
                  <RotateCcw size={12} />
                </button>
              </div>
            )}

            {/* Left-edge Load More Prompt */}
            {s.leftEdgePrompt && (
              <button
                onClick={() => {
                  const nextWin = s.win === "7d" ? "14d" : s.win === "14d" ? "30d" : "90d";
                  s.setFilterState({ win: nextWin, leftEdgePrompt: false });
                }}
                className="absolute left-3 top-3 z-20 px-2.5 py-1 rounded-md bg-[#12161f]/95 border border-white/[0.12] text-[11.5px] font-medium text-[#e2e8f0] shadow-lg hover:bg-[#1a202e]"
              >
                &larr; Load Earlier History
              </button>
            )}

            {/* Floating Trade Bubble + Wall Hover Inspector Card (Isolated from App re-renders) */}
            <FloatingHoverInspector
              slot={hoverWallSlot}
              sym={s.sym}
              tf={s.tf}
              priceStep={s.data?.priceStep}
              priceDecimals={s.data?.priceDecimals}
              mainElRef={mainElRef}
            />

            {/* Non-Blocking Bottom-Left Level Hit & Live Trade Signal Notifications */}
            <div
              id="hitToastContainer"
              className="pointer-events-none absolute left-3 bottom-3 z-30 flex flex-col gap-1.5 max-w-[262px]"
            >
              {s.tradeSpikeAlerts.slice(0, 2).map(({ signal }) => {
                const pol = spikePolarity(signal.side);
                return (
                  <div
                    key={`spike:${signal.id}`}
                    className={`pointer-events-auto trade-spike-popup ${signal.side === "long" ? "is-long" : "is-short"}`}
                    role="alert"
                  >
                    <button
                      type="button"
                      className="trade-spike-popup-main"
                      onClick={() => {
                        inspectTradeSpike(signal);
                        s.dismissTradeSpikeAlert(signal.id);
                      }}
                    >
                      <div className="trade-spike-popup-title">
                        <Radio size={11} aria-hidden="true" />
                        <span className="trade-spike-popup-sym">{signal.sym}</span>
                        <span className={`trade-spike-popup-pol is-${pol}`}>{POLARITY_LABEL[pol]}</span>
                        <span className="trade-spike-popup-dir">{signal.side === "long" ? "BUY · SPK" : "SELL · SPK"}</span>
                      </div>
                      <div className="trade-spike-popup-sub">
                        <span className="trade-spike-popup-time">{formatPopupUtc(signal.confirmedAt)}</span>
                        <span className="trade-spike-popup-sep">·</span>
                        <span>{fmtUsd(signal.liquidationUsd)}{Number.isFinite(signal.zScore) ? ` (Z${signal.zScore!.toFixed(1)})` : ""}</span>
                      </div>
                    </button>
                    <button
                      type="button"
                      className="trade-spike-popup-close"
                      aria-label={`Dismiss ${signal.sym} spike alert`}
                      onClick={() => s.dismissTradeSpikeAlert(signal.id)}
                    >
                      ×
                    </button>
                  </div>
                );
              })}
              {s.hitToasts.slice(0, 2).map((t) => (
                <button
                  key={t.id}
                  onClick={() => {
                    if (t.kind === "bos_confirm" || t.kind === "bos_watch") {
                      if (t.sym && t.sym !== s.sym) s.setSym(t.sym);
                      s.setDrawer(true, "signals");
                      s.setFilterState({ sigFilter: "lqb" });
                      if (!s.showSignals) s.toggleFlag("showSignals");
                      if (!s.showVwap) s.toggleFlag("showVwap");
                    } else if (t.title.includes("SWEEP") || t.title.includes("⏱")) {
                      s.setSideTab("sweep");
                      showOrderFlow();
                    }
                    s.dismissToast(t.id);
                  }}
                  className={`pointer-events-auto px-2.5 py-1.5 rounded-lg border shadow-lg cursor-pointer backdrop-blur-md text-[10px] text-left transition hover:brightness-110 ${
                    t.kind === "bos_confirm"
                      ? t.side === "long"
                        ? "bg-[#061c1a]/95 border-[#00e5a8]/75 text-[#d1fae5]"
                        : "bg-[#220a15]/95 border-[#f43f5e]/75 text-[#ffe4e6]"
                      : t.kind === "bos_watch"
                        ? "bg-[#1a1507]/95 border-amber-400/70 text-amber-100"
                        : t.title.includes("SWEEP")
                          ? "bg-[#1c1407]/95 border-amber-400/55 text-amber-100"
                          : t.side === "short"
                            ? "bg-[#190d16]/95 border-[#f43f5e]/45 text-[#ffd0dc]"
                            : "bg-[#07191d]/95 border-[#00e5a8]/45 text-[#b8ffea]"
                  }`}
                >
                  <div className="font-bold truncate">{t.title}</div>
                  <div className="text-[9px] opacity-80 truncate">{t.subtitle}</div>
                </button>
              ))}
            </div>
          </div>

          {/* Resizable Subpane 1: Aggregated Liquidations */}
          {!(s.subMode === "off" || s.subMode === "wt") && (
            <div
              role="separator"
              aria-orientation="horizontal"
              aria-label="Resize liquidations pane"
              onMouseDown={(e) => startPaneResize("liq", e)}
              className="pane-resizer"
            />
          )}
          <div
            style={{ height: `${liqPaneH}px` }}
            className={`${
              s.subMode === "off" || s.subMode === "wt" ? "hidden" : "flex"
            } chart-subpane liq-subpane`}
          >
            <div className="px-2.5 py-0.5 text-[9.5px] font-mono text-[#8b94a8] flex items-center justify-between">
              <SubpaneLiqLabelSlot slot={hoverHudSlot} subMode={s.subMode} />
            </div>
            <div ref={subElRef} className="flex-1 min-h-0" />
          </div>

          {/* Resizable Subpane 2: WaveTrend 10/21 */}
          {(s.subMode === "all" || s.subMode === "wt") && (
            <div
              role="separator"
              aria-orientation="horizontal"
              aria-label="Resize WaveTrend pane"
              onMouseDown={(e) => startPaneResize("wt", e)}
              className="pane-resizer"
            />
          )}
          <div
            style={{ height: `${wtPaneH}px` }}
            className={`${
              s.subMode === "all" || s.subMode === "wt" ? "flex" : "hidden"
            } chart-subpane wt-subpane`}
          >
            <div className="px-2.5 py-0.5 text-[9.5px] font-mono text-[#8b94a8] flex items-center justify-between">
              <span>WaveTrend (WT1 / WT2)</span>
            </div>
            <div ref={wtElRef} className="flex-1 min-h-0" />
          </div>
            </div>
          </div>
        </main>

        {!s.zenMode && (
          <div
            role="separator"
            aria-orientation="vertical"
            aria-label="Resize order flow panel"
            onMouseDown={startDockResize}
            className="dock-resizer"
            title="Drag to resize Order Flow panel"
          />
        )}

        {!s.zenMode && (
          <RightOrderFlowDock
            chartCtrl={chartCtrlRef}
            onCloseMobile={closeOrderFlow}
            onInspectTradeSignal={inspectTradeSpike}
            onInspectTradeWatch={inspectTradeWatch}
            onInspectBosWatch={inspectBosWatch}
            onInspectBosSignal={inspectBosSignal}
          />
        )}
      </div>

      <AnimatePresence initial={false}>
        {!s.zenMode && s.drawerOpen && <BottomAnalyticsDrawer key="analytics" chartCtrl={chartCtrlRef} />}
      </AnimatePresence>
      <footer className="workspace-footer">
        <nav className="analytics-nav" aria-label="Analytics panels">
          {!s.zenMode && <>
            {([ ["signals", "Signals"], ["walls", "Walls"], ["conf", "Conf & GEX"], ["quant", "Quant"] ] as const).map(([tab, label]) => {
              const active = s.drawerOpen && s.studioTab === tab;
              return <button key={tab} onClick={() => s.setDrawer(!active, tab)} aria-expanded={active} className="analytics-tab">{label}</button>;
            })}
            <ChromeDisclosure className="analytics-more" label={<span>More</span>}>{() => (
              <div className="analytics-extra">
                {([ ["icebergs", "Icebergs"], ["live", "ML Engine"], ["strats", "Strategy Lab"] ] as const).map(([tab, label]) => (
                  <button key={tab} className="analytics-tab" aria-expanded={s.drawerOpen && s.studioTab === tab} onClick={(event) => {
                    s.setDrawer(!(s.drawerOpen && s.studioTab === tab), tab);
                    const disclosure = event.currentTarget.closest("details");
                    if (disclosure) { disclosure.open = false; disclosure.querySelector("summary")?.focus(); }
                  }}>{label}</button>
                ))}
              </div>
            )}</ChromeDisclosure>
          </>}
          <button className="analytics-tab replay-toggle" disabled={candlesLen < 2} aria-pressed={replayActive}
            title={replayActive ? "Exit replay" : "Enter replay"} onClick={() => {
              setReplayPlaying(false);
              useTerminalStore.setState({ replayBarIdx: replayActive ? -1 : Math.max(0, candlesLen - 25) });
            }}>
            {replayActive ? <><X size={12} /> Exit replay</> : <><Play size={12} /> Replay</>}
          </button>
        </nav>
        {s.latestLiquidation && <span className="workspace-print" title={s.latestLiquidation}>{s.latestLiquidation}</span>}
        <WorkspaceClockSlot slot={nowTickSlot} />
      </footer>

      {/* CMD+K SPOTLIGHT MODAL */}
      <CommandPaletteModal onShowFlow={showOrderFlow} />
    </div>
  );
};
