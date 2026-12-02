import React, { useEffect, useMemo, useRef, useState } from "react";
import { Bell, Clock, Pause, Play, Radar, RotateCcw, Sparkles, TrendingUp, X } from "lucide-react";
import {
  ChartController,
  HoverHudPayload,
  HoverWallState,
  mountLegendCharts,
} from "./charts/LegendChartEngine";
import { BottomAnalyticsDrawer } from "./components/BottomAnalyticsDrawer";
import { CommandPaletteModal } from "./components/CommandPaletteModal";
import { LeftToolRail } from "./components/LeftToolRail";
import { RightOrderFlowDock } from "./components/RightOrderFlowDock";
import { WorkspaceHeader } from "./components/WorkspaceHeader";
import {
  evaluateSweepZoneAlerts,
  loadAll,
  loadChart,
  loadDomSnapshot,
  loadFootprintBars,
  loadIcebergs,
  loadLiqTape,
  loadLiveEngine,
  loadSweepRadar,
  loadSweepTiming,
  loadWhales,
  refreshLiveStats,
} from "./services/wsManager";
import { useTerminalStore } from "./store/terminalStore";
import {
  computeLiveZoneCountdownSec,
  fmtPx,
  fmtReverseTimer,
  fmtUsd,
  formatCandleCountdown,
} from "./utils/formatters";

const QUICK_RANGES = [
  ["24h", "1D"],
  ["5d", "5D"],
  ["7d", "1W"],
  ["30d", "1M"],
  ["all", "ALL"],
] as const;

export const App: React.FC = () => {
  const s = useTerminalStore();
  const mainElRef = useRef<HTMLDivElement | null>(null);
  const subElRef = useRef<HTMLDivElement | null>(null);
  const wtElRef = useRef<HTMLDivElement | null>(null);
  const chartCtrlRef = useRef<ChartController | null>(null);

  const [hoverWall, setHoverWall] = useState<HoverWallState>({ wall: null, x: 0, y: 0 });
  const [hoverHud, setHoverHud] = useState<HoverHudPayload | null>(null);
  const [replayPlaying, setReplayPlaying] = useState(false);
  const [utcNow, setUtcNow] = useState(() => new Date().toISOString().slice(11, 19));
  const [nowTickMs, setNowTickMs] = useState(() => Date.now());
  const [candleCd, setCandleCd] = useState(() => formatCandleCountdown(s.tf));
  const [axisCdY, setAxisCdY] = useState<number | null>(null);
  const [axisW, setAxisW] = useState(84);

  const syncAxisCdPos = () => {
    const ctrl = chartCtrlRef.current;
    const lp = useTerminalStore.getState().livePrice;
    if (!ctrl || lp == null) {
      setAxisCdY(null);
      return;
    }
    const y = ctrl.getPriceY(lp);
    const maxH = mainElRef.current?.clientHeight || 400;
    if (y === null || y < 12 || y > maxH - 28) {
      setAxisCdY(null);
    } else {
      setAxisCdY(y);
      setAxisW(ctrl.getPriceScaleWidth());
    }
  };

  // Mount LightWeightCharts engine + sub-second live API timers
  useEffect(() => {
    if (!mainElRef.current || !subElRef.current || !wtElRef.current) return;
    const ctrl = mountLegendCharts(
      mainElRef.current,
      subElRef.current,
      wtElRef.current,
      setHoverWall,
      setHoverHud,
    );
    chartCtrlRef.current = ctrl;

    const flowTimer = window.setInterval(() => {
      const cur = useTerminalStore.getState();
      loadLiqTape();
      if (cur.sideTab === "ice" || cur.showIcebergs) loadIcebergs();
      if (cur.sideTab === "dom") loadDomSnapshot();
    }, 2000);
    const whalesTimer = window.setInterval(() => {
      const cur = useTerminalStore.getState();
      if (cur.sideTab === "whales" || cur.showWhaleOrders) loadWhales();
    }, 12000);
    const statsTimer = window.setInterval(refreshLiveStats, 1500);
    const chartBgTimer = window.setInterval(() => {
      if (useTerminalStore.getState().replayBarIdx < 0) loadChart(false, true);
    }, 8000);
    const engineTimer = window.setInterval(loadLiveEngine, 12000);
    const sweepTimer = window.setInterval(() => {
      if (useTerminalStore.getState().replayBarIdx < 0) void loadSweepTiming();
    }, 10000);
    const radarTimer = window.setInterval(() => {
      void loadSweepRadar();
    }, 20000);
    const sweepSecTick = window.setInterval(() => {
      const cur = useTerminalStore.getState();
      setNowTickMs(Date.now());
      evaluateSweepZoneAlerts();
      if (cur.showSweepTimers && cur.sweepTiming?.ok && cur.replayBarIdx < 0) {
        ctrl.redraw();
      }
    }, 1000);
    const clockTimer = window.setInterval(() => {
      const nowMs = Date.now();
      const curState = useTerminalStore.getState();
      setUtcNow(new Date(nowMs).toISOString().slice(11, 19));
      setCandleCd(formatCandleCountdown(curState.tf, nowMs));
      syncAxisCdPos();
    }, 250);

    return () => {
      window.clearInterval(flowTimer);
      window.clearInterval(whalesTimer);
      window.clearInterval(statsTimer);
      window.clearInterval(chartBgTimer);
      window.clearInterval(engineTimer);
      window.clearInterval(sweepTimer);
      window.clearInterval(radarTimer);
      window.clearInterval(sweepSecTick);
      window.clearInterval(clockTimer);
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

  // Trigger resize after drawer or sub-pane transitions
  useEffect(() => {
    const id = window.setTimeout(() => chartCtrlRef.current?.resize(), 220);
    return () => window.clearTimeout(id);
  }, [s.drawerOpen, s.drawerTall, s.subMode, s.zenMode, s.showFpDrawer]);

  // Replay playback loop
  useEffect(() => {
    if (!replayPlaying) return;
    const id = window.setInterval(() => {
      const cur = useTerminalStore.getState();
      const total = cur.data?.candles?.length || 0;
      if (total <= 1) {
        setReplayPlaying(false);
        return;
      }
      const next = cur.replayBarIdx < 0 ? Math.max(0, total - 30) : Math.min(total - 1, cur.replayBarIdx + 1);
      useTerminalStore.setState({ replayBarIdx: next });
      if (next >= total - 1) setReplayPlaying(false);
    }, 320);
    return () => window.clearInterval(id);
  }, [replayPlaying]);

  // Global keyboard shortcuts
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const tag = (e.target as HTMLElement | null)?.tagName;
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
      if (e.metaKey || e.ctrlKey || e.altKey) return;
      const st = useTerminalStore.getState();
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
          if (total > 0) {
            e.preventDefault();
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
    if (!d?.candles?.length) return "Loading deep order-flow telemetry...";
    const last = d.candles[d.candles.length - 1];
    const mShort = (d.walls || []).filter((w: any) => w.side === "short" && w.status === "ACTIVE").sort((a: any, b: any) => b.peak_usd - a.peak_usd)[0];
    const mLong = (d.walls || []).filter((w: any) => w.side === "long" && w.status === "ACTIVE").sort((a: any, b: any) => b.peak_usd - a.peak_usd)[0];
    const parts = [
      `${s.sym} ${s.tf.toUpperCase()} M${s.model}`,
      `Close ${fmtPx(last.close)}`,
    ];
    if (mShort) parts.push(`MaxS ${fmtPx(mShort.price)} (${fmtUsd(mShort.peak_usd)})`);
    if (mLong) parts.push(`MaxL ${fmtPx(mLong.price)} (${fmtUsd(mLong.peak_usd)})`);
    return parts.join(" · ");
  }, [s.data, s.sym, s.tf, s.model]);

  const hudSweepInfo = useMemo(() => {
    const st = s.sweepTiming;
    if (!st?.ok) return null;
    const candidates = [
      ...(st.short_walls_above || []).slice(0, 2),
      ...(st.long_walls_below || []).slice(0, 2),
    ];
    if (!candidates.length) return null;
    let best = candidates[0];
    let bestRem = computeLiveZoneCountdownSec(best, st.computed_at_ms, st.spot_price, s.livePrice, s.sweepTimerMode, nowTickMs);
    for (let i = 1; i < candidates.length; i++) {
      const r = computeLiveZoneCountdownSec(candidates[i], st.computed_at_ms, st.spot_price, s.livePrice, s.sweepTimerMode, nowTickMs);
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
  }, [s.sweepTiming, s.livePrice, s.sweepTimerMode, nowTickMs]);

  const hudCrossAssetAlert = useMemo(() => {
    const items = s.sweepRadar?.items || [];
    let best: { sym: string; side: "short" | "long"; remSec: number; cdStr: string; price: number } | null = null;
    for (const item of items) {
      if (item.sym === s.sym) continue;
      const rem = computeLiveZoneCountdownSec(
        item.hottest_zone,
        item.computed_at_ms,
        item.spot_price,
        null,
        s.sweepTimerMode,
        nowTickMs,
      );
      if (rem <= s.sweepAlertLeadMin * 60 && (item.hottest_zone.sweep_prob["4h"] || 0) >= 0.25) {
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
  }, [s.sweepRadar, s.sym, s.sweepTimerMode, s.sweepAlertLeadMin, nowTickMs]);

  const gex = s.gexData;
  const activeWallsCount = (s.data?.walls || []).filter((w: any) => w.status === "ACTIVE").length;
  const candlesLen = s.data?.candles?.length || 0;

  return (
    <div className="h-screen w-screen flex flex-col bg-[#060913] text-[#eef4ff] overflow-hidden select-none">
      {/* TOP HEADER */}
      {!s.zenMode && <WorkspaceHeader chartCtrl={chartCtrlRef} />}

      {/* MAIN WORKSPACE ROW */}
      <div className="flex-1 min-h-0 flex overflow-hidden">
        {/* LEFT TOOL RAIL */}
        {!s.zenMode && <LeftToolRail chartCtrl={chartCtrlRef} />}

        {/* CENTER CHART + SUBPANES */}
        <main className="flex-1 min-w-0 flex flex-col relative bg-[#060913] overflow-hidden">
          {/* Borderless HUD Bar */}
          <div className="flex items-center justify-between gap-2 px-3 py-1 bg-[#0a101d]/90 border-b border-sky-400/[0.11] text-[10.5px] font-mono tab-num z-10 shrink-0 flex-wrap">
            <div className="flex items-center gap-1.5 min-w-0 flex-wrap">
              {hoverHud?.ohlcHtml ? (
                <span className="truncate text-[#eef4ff]" dangerouslySetInnerHTML={{ __html: hoverHud.ohlcHtml }} />
              ) : (
                <span className="truncate text-[#9db0d1]">{s.customHudText || defaultHudSummary}</span>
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
              {s.highlightedLevels.length > 0 && (
                <button
                  onClick={() => { s.clearLevelHighlights(); chartCtrlRef.current?.redraw(); }}
                  className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded bg-amber-400/15 text-amber-300 border border-amber-400/35 text-[9.5px] font-bold shrink-0"
                >
                  <span>Clear Pin</span>
                  <X className="w-2.5 h-2.5" />
                </button>
              )}
            </div>

            <div className="flex items-center gap-1 shrink-0">
              {hudCrossAssetAlert && (
                <button
                  id="hudCrossAssetAlertPill"
                  onClick={() => {
                    s.setSym(hudCrossAssetAlert.sym);
                    s.setSideTab("sweep");
                    if (!s.showFpDrawer) s.toggleFlag("showFpDrawer");
                  }}
                  className="inline-flex items-center gap-1 px-2 py-0.5 rounded border border-amber-400/60 bg-amber-500/25 text-amber-200 text-[9.5px] font-extrabold animate-pulse cursor-pointer"
                  title={`Hands-Free Radar Alert: ${hudCrossAssetAlert.sym} ${hudCrossAssetAlert.side.toUpperCase()} sweep zone $${fmtPx(hudCrossAssetAlert.price)} in ${hudCrossAssetAlert.cdStr} — Click to switch`}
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
                    s.setSideTab("sweep");
                    if (!s.showFpDrawer) s.toggleFlag("showFpDrawer");
                    if (!s.showSweepTimers) s.toggleFlag("showSweepTimers");
                  }}
                  className={`inline-flex items-center gap-1 px-2 py-0.5 rounded border text-[9.5px] font-bold transition cursor-pointer ${
                    hudSweepInfo.remSec <= 1800
                      ? "bg-amber-400/20 text-amber-200 border-amber-400/55 shadow-[0_0_10px_rgba(245,158,11,0.18)]"
                      : hudSweepInfo.zone.side === "short"
                        ? "bg-[#00e5a8]/15 text-[#00e5a8] border-[#00e5a8]/40"
                        : "bg-[#ff3b6b]/15 text-[#ff8aa6] border-[#ff3b6b]/40"
                  }`}
                  title={`Next Predicted ${s.sym} Heatmap Sweep Zone ($${fmtPx(hudSweepInfo.zone.zone_low)}–$${fmtPx(hudSweepInfo.zone.zone_high)}) · Click to open Sweep Radar`}
                >
                  <Clock className="w-3 h-3" />
                  <span>
                    {hudSweepInfo.zone.side === "short" ? "S↑" : "L↓"} ${fmtPx(hudSweepInfo.zone.wall_price)} · {hudSweepInfo.cdStr} ({hudSweepInfo.p4}%)
                  </span>
                </button>
              )}

              <button
                onClick={() => s.toggleFlag("showVwap")}
                className={`inline-flex items-center gap-1 px-2 py-0.5 rounded border text-[9.5px] font-bold transition ${
                  s.showVwap
                    ? "bg-sky-400/15 text-sky-300 border-sky-400/40"
                    : "bg-white/[0.03] text-[#64789c] border-white/10"
                }`}
                title="Toggle Session VWAP & +/-1σ Bands (V)"
              >
                <TrendingUp className="w-3 h-3" />
                <span>VWAP: {s.showVwap ? "ON" : "OFF"}</span>
              </button>

              <button
                id="gexToggleBtn"
                onClick={() => s.toggleFlag("showGex")}
                className={`inline-flex items-center gap-1 px-2 py-0.5 rounded border text-[9.5px] font-bold transition ${
                  s.showGex && gex?.available
                    ? "bg-fuchsia-500/15 text-fuchsia-200 border-fuchsia-400/45"
                    : "bg-white/[0.03] text-[#64789c] border-white/10"
                }`}
                title="Toggle Options GEX Levels: Flip / P1 / N1 / 1D Move (G)"
              >
                <Sparkles className="w-3 h-3" />
                <span>
                  GEX: {s.showGex ? (gex?.available ? `${gex.regime?.startsWith("POSITIVE") ? "+PIN" : "-VOL"}` : "N/A") : "OFF"}
                </span>
              </button>

              <button
                id="whalesToggleBtn"
                onClick={() => s.toggleFlag("showWhaleOrders")}
                className={`inline-flex items-center gap-1 px-2 py-0.5 rounded border text-[9.5px] font-bold transition ${
                  s.showWhaleOrders
                    ? "bg-teal-400/15 text-teal-200 border-teal-400/40"
                    : "bg-white/[0.03] text-[#64789c] border-white/10"
                }`}
                title="Toggle Live Hyperliquid / Hyperdash Whale Resting Order Lines"
              >
                <Radar className="w-3 h-3" />
                <span>Whales: {s.showWhaleOrders ? "ON" : "OFF"}</span>
              </button>

              <button
                onClick={() => {
                  const next = s.replayBarIdx >= 0 ? -1 : Math.max(0, candlesLen - 25);
                  setReplayPlaying(false);
                  useTerminalStore.setState({ replayBarIdx: next });
                }}
                className={`inline-flex items-center gap-1 px-2 py-0.5 rounded border text-[9.5px] font-bold ${
                  s.replayBarIdx >= 0
                    ? "bg-cyan-400/20 text-cyan-200 border-cyan-400/45"
                    : "bg-white/[0.03] text-[#9db0d1] border-white/10"
                }`}
              >
                {replayPlaying ? <Pause className="w-3 h-3" /> : <Play className="w-3 h-3" />}
                <span>{s.replayBarIdx >= 0 ? `Bar ${s.replayBarIdx + 1}/${candlesLen}` : "Replay"}</span>
              </button>

              {s.replayBarIdx >= 0 && (
                <button
                  onClick={() => setReplayPlaying((p) => !p)}
                  className="px-1.5 py-0.5 rounded bg-cyan-500/20 text-cyan-200 text-[9.5px] font-bold"
                >
                  {replayPlaying ? "Pause" : "Step"}
                </button>
              )}

              <button
                onClick={() => chartCtrlRef.current?.resetAllScales(true)}
                className="p-1 rounded bg-white/[0.04] hover:bg-white/10 text-[#9db0d1]"
                title="Reset Chart Scales"
              >
                <RotateCcw className="w-3 h-3" />
              </button>
            </div>
          </div>

          {/* Primary Chart Viewport */}
          <div className="relative flex-1 min-h-0">
            <div ref={mainElRef} className="w-full h-full" />

            {/* TradingView-style Candle Close Countdown attached below Y-axis Live Price Badge */}
            {axisCdY !== null && s.livePrice != null && s.replayBarIdx < 0 && (
              <div
                id="axisCandleCountdown"
                style={{
                  top: Math.round(axisCdY + 9),
                  right: 2,
                  width: Math.max(66, axisW - 5),
                }}
                className={`pointer-events-none absolute z-20 h-[15px] rounded-b-[4px] flex items-center justify-center font-mono text-[9.5px] font-extrabold tab-num tracking-tight shadow-md border-t border-black/25 ${
                  (s.livePrice ?? 0) >= (s.lastCandleOpen ?? s.livePrice ?? 0)
                    ? "bg-[#00b887] text-[#04130f]"
                    : "bg-[#d92652] text-white"
                }`}
                title="Time remaining to close the current candle"
              >
                {candleCd}
              </div>
            )}

            {/* Left-edge Load More Prompt */}
            {s.leftEdgePrompt && (
              <button
                onClick={() => {
                  const nextWin = s.win === "7d" ? "14d" : s.win === "14d" ? "30d" : "90d";
                  s.setFilterState({ win: nextWin, leftEdgePrompt: false });
                }}
                className="absolute left-3 top-3 z-20 px-2.5 py-1 rounded-lg bg-[#0f172a]/90 border border-sky-400/40 text-[10.5px] font-semibold text-sky-200 shadow-lg hover:bg-sky-500/25"
              >
                &larr; Load Earlier History
              </button>
            )}

            {/* Floating Wall Hover Tooltip */}
            {hoverWall.wall && (
              <div
                style={{
                  left: Math.min(window.innerWidth - 260, Math.max(12, hoverWall.x + 16)),
                  top: Math.max(12, hoverWall.y - 12),
                }}
                className="pointer-events-none absolute z-30 w-56 p-2.5 rounded-xl bg-[#0f172a]/95 border border-sky-400/35 shadow-2xl text-[10.5px] font-mono backdrop-blur-md"
              >
                <div className="flex items-center justify-between font-bold">
                  <span className={hoverWall.wall.side === "short" ? "text-[#ff3b6b]" : "text-[#00e5a8]"}>
                    {hoverWall.wall.side.toUpperCase()} LIQ WALL · {hoverWall.wall.tier}
                  </span>
                  <span className="text-amber-300">{fmtUsd(hoverWall.wall.peak_usd)}</span>
                </div>
                <div className="text-[#eef4ff] font-bold mt-0.5">${fmtPx(hoverWall.wall.price)}</div>
                <div className="text-[#9db0d1] text-[9.5px] mt-1 space-y-0.5">
                  <div>Status: {hoverWall.wall.status} ({hoverWall.wall.dist_pct.toFixed(2)}%)</div>
                  <div>Reaction: {hoverWall.wall.reaction} · Bounce {hoverWall.wall.bounce_pct.toFixed(2)}%</div>
                </div>
              </div>
            )}

            {/* Level Hit & Hands-Free Pre-Sweep Toast Container */}
            <div
              id="hitToastContainer"
              className="absolute right-24 top-3 z-30 flex flex-col gap-1.5 max-w-[310px]"
            >
              {s.hitToasts.map((t) => (
                <div
                  key={t.id}
                  onClick={() => {
                    if (t.title.includes("SWEEP") || t.title.includes("⏱")) {
                      s.setSideTab("sweep");
                      if (!s.showFpDrawer) s.toggleFlag("showFpDrawer");
                    }
                    s.dismissToast(t.id);
                  }}
                  className={`px-3 py-2 rounded-xl border shadow-xl cursor-pointer backdrop-blur-md text-[10.5px] ${
                    t.title.includes("SWEEP")
                      ? "bg-[#241908]/95 border-amber-400/60 text-amber-100"
                      : t.side === "short"
                        ? "bg-[#1a1024]/95 border-[#ff3b6b]/45 text-[#ffd0dc]"
                        : "bg-[#081d21]/95 border-[#00e5a8]/45 text-[#b8ffea]"
                  }`}
                >
                  <div className="font-bold">{t.title}</div>
                  <div className="text-[9.5px] opacity-80 mt-0.5">{t.subtitle}</div>
                </div>
              ))}
            </div>
          </div>

          {/* Subpane 1: Aggregated Liquidations */}
          <div
            className={`${
              s.subMode === "off" || s.subMode === "wt" ? "hidden" : "flex"
            } flex-col h-[108px] border-t border-sky-400/[0.12] shrink-0 relative`}
          >
            <div className="px-2.5 py-0.5 text-[9.5px] font-mono text-[#9db0d1] bg-[#0a101d]/60 flex items-center justify-between">
              <span>Aggregated &amp; Synth Liquidations {hoverHud?.subLiqText ? `· ${hoverHud.subLiqText}` : ""}</span>
              <div className="flex items-center gap-1">
                {(["all", "liqs", "wt", "oicvd", "off"] as const).map((m) => (
                  <button
                    key={m}
                    onClick={() => s.setSubMode(m)}
                    className={`px-1.5 py-[1px] rounded text-[8.5px] font-bold uppercase ${
                      s.subMode === m ? "bg-sky-500/25 text-sky-200" : "text-[#64789c] hover:text-[#eef4ff]"
                    }`}
                  >
                    {m}
                  </button>
                ))}
              </div>
            </div>
            <div ref={subElRef} className="flex-1 min-h-0" />
          </div>

          {/* Subpane 2: WaveTrend 10/21 */}
          <div
            className={`${
              s.subMode === "all" || s.subMode === "wt" ? "flex" : "hidden"
            } flex-col h-[92px] border-t border-sky-400/[0.12] shrink-0 relative`}
          >
            <div className="px-2.5 py-0.5 text-[9.5px] font-mono text-[#9db0d1] bg-[#0a101d]/60 flex items-center justify-between">
              <span>WaveTrend Oscillator (WT1 / WT2)</span>
              {s.subMode === "wt" && (
                <button
                  onClick={() => s.setSubMode("all")}
                  className="text-[9px] text-sky-300 hover:underline"
                >
                  Show All Panes
                </button>
              )}
            </div>
            <div ref={wtElRef} className="flex-1 min-h-0" />
          </div>
        </main>

        {/* RIGHT ORDER-FLOW DOCK */}
        {!s.zenMode && <RightOrderFlowDock chartCtrl={chartCtrlRef} />}
      </div>

      {/* EXPANDABLE ANALYTICS STUDIO DRAWER */}
      {!s.zenMode && <BottomAnalyticsDrawer chartCtrl={chartCtrlRef} />}

      {/* BOTTOM FOOTER DOCK */}
      <footer className="h-[34px] shrink-0 px-2.5 bg-[#0a101d] border-t border-sky-400/[0.14] flex items-center justify-between gap-2 text-[10.5px] font-mono">
        <div className="flex items-center gap-1.5 overflow-x-auto">
          <div className="inline-flex items-center rounded-md bg-[#060913] border border-sky-400/[0.14] p-0.5">
            {QUICK_RANGES.map(([val, lbl]) => (
              <button
                key={val}
                onClick={() => s.setWin(val)}
                className={`px-1.5 py-0.5 rounded text-[9.5px] font-bold ${
                  s.win === val ? "bg-sky-500 text-white" : "text-[#64789c] hover:text-[#eef4ff]"
                }`}
              >
                {lbl}
              </button>
            ))}
          </div>

          <div className="h-4 w-px bg-sky-400/[0.14]" />

          {([
            ["signals", `Signals (${(s.sigData?.signals || []).length})`],
            ["walls", `Walls (${activeWallsCount})`],
            ["conf", `Conf & GEX`],
            ["icebergs", `Icebergs (${s.iceEvents.length})`],
            ["live", `ML Engine (${(s.liveEngine?.active_setups || []).length})`],
          ] as const).map(([tab, lbl]) => {
            const active = s.drawerOpen && s.studioTab === tab;
            return (
              <button
                key={tab}
                onClick={() => s.setDrawer(!active, tab)}
                className={`px-2 py-0.5 rounded-md font-sans font-semibold text-[10px] border transition whitespace-nowrap ${
                  active
                    ? "bg-sky-500/20 text-sky-200 border-sky-400/45"
                    : "bg-white/[0.03] text-[#9db0d1] border-transparent hover:bg-white/[0.06]"
                }`}
              >
                {lbl}
              </button>
            );
          })}
        </div>

        <div className="flex items-center gap-3 shrink-0">
          {s.forcePrints[0] && (
            <span className="hidden lg:inline truncate max-w-[360px] text-[10px] text-amber-300">
              {s.forcePrints[0]}
            </span>
          )}
          <span className="text-[#64789c]">{utcNow} UTC</span>
        </div>
      </footer>

      {/* CMD+K SPOTLIGHT MODAL */}
      <CommandPaletteModal />
    </div>
  );
};
