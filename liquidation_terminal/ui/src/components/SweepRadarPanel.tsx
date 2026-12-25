import React, { useEffect, useMemo, useState } from "react";
import { Bell, BellOff, Clock, Crosshair, Download, RefreshCw, Volume2, Zap } from "lucide-react";
import { ChartController } from "../charts/LegendChartEngine";
import { playSweepRadarChime } from "../services/audioAlerts";
import { loadDeepTrades, loadSweepRadar, loadSweepTiming } from "../services/wsManager";
import { useShallow } from "zustand/react/shallow";
import { useTerminalStore } from "../store/terminalStore";
import { ASSET_META, isFxSym, RADAR_PACK_OPTIONS, SweepZonePrediction } from "../types/terminal";
import {
  computeLiveZoneCountdownSec,
  fmtPx,
  fmtReverseTimer,
  fmtUsd,
  makeLevelKey,
} from "../utils/formatters";
import {
  extractZScoreSweepRecords,
  LIQ_Z_MODES,
  LiqZMode,
  resolveLiqZConfig,
  SweepZRecord,
} from "../utils/liqZScore";

interface Props {
  chartCtrl: React.MutableRefObject<ChartController | null>;
}

type SweepSubView = "all" | "records" | "radar";
type SweepRecordSource = "candles" | "tape" | "universe";
type SweepSideFilter = "all" | "short" | "long";

function regimeBadgeStyle(regime: string, remSec: number): { cls: string; label: string } {
  if (remSec === 0) {
    return {
      cls: "bg-amber-400/25 text-amber-200 border-amber-300/60 animate-pulse",
      label: "SWEEPING NOW",
    };
  }
  switch (regime) {
    case "IMMINENT_SWEEP":
      return {
        cls: "bg-amber-500/25 text-amber-200 border-amber-400/55 animate-pulse",
        label: "IMMINENT",
      };
    case "RED_ALERT_IGNITED":
      return {
        cls: "bg-[#ff3b6b]/20 text-rose-200 border-[#ff3b6b]/50",
        label: "RED ALERT",
      };
    case "ELEVATED_HAZARD":
      return {
        cls: "bg-orange-500/20 text-orange-200 border-orange-400/45",
        label: "ELEVATED",
      };
    case "DORMANT_CUSHIONED":
      return {
        cls: "bg-slate-500/15 text-slate-300 border-slate-400/25",
        label: "DORMANT",
      };
    default:
      return {
        cls: "bg-sky-500/15 text-sky-200 border-sky-400/35",
        label: "DIFFUSIVE",
      };
  }
}

function shortReactionLabel(reaction: string | null): string | null {
  if (!reaction) return null;
  if (reaction === "SWEEP_REVERSAL") return "REV";
  if (reaction === "CASCADE_BREAK") return "CASC";
  if (reaction === "ABSORBED_CHOP") return "ABS";
  if (reaction === "JUST_SWEPT") return "NEW";
  return reaction;
}

function zBadgeClass(z: number): string {
  if (z >= 3.0) return "bg-[#f23645]/18 text-[#fda4af] border-[#f23645]/40";
  if (z >= 2.5) return "bg-amber-500/16 text-amber-200 border-amber-400/35";
  return "bg-white/[0.07] text-[#e2e8f0] border-white/[0.16]";
}

export const SweepRadarPanel = React.memo(function SweepRadarPanel(props: Props) {
  const { chartCtrl } = props;
  const s = useTerminalStore(useShallow((state) => ({
    data: state.data,
    deepTrades: state.deepTrades,
    deepTradesSeeded: state.deepTradesSeeded,
    liqZMode: state.liqZMode,
    livePrice: state.livePrice,
    pinLevel: state.pinLevel,
    setFilterState: state.setFilterState,
    setSym: state.setSym,
    setWin: state.setWin,
    showSweepTimers: state.showSweepTimers,
    sideTab: state.sideTab,
    sweepAlertLeadMin: state.sweepAlertLeadMin,
    sweepAlertsOn: state.sweepAlertsOn,
    sweepRadar: state.sweepRadar,
    sweepRadarLoading: state.sweepRadarLoading,
    sweepRadarPack: state.sweepRadarPack,
    sweepTimerMode: state.sweepTimerMode,
    sweepTiming: state.sweepTiming,
    sym: state.sym,
    tf: state.tf,
    toggleFlag: state.toggleFlag,
    tradeSpikeSignals: state.tradeSpikeSignals,
    tradeSpikeWatches: state.tradeSpikeWatches,
    win: state.win,
  })));
  const [nowMs, setNowMs] = useState(() => Date.now());
  const [notifPerm, setNotifPerm] = useState<string>(() =>
    typeof Notification !== "undefined" ? Notification.permission : "unsupported",
  );
  const [subView, setSubView] = useState<SweepSubView>("all");
  const [recSource, setRecSource] = useState<SweepRecordSource>("candles");
  const [sideFilter, setSideFilter] = useState<SweepSideFilter>("all");
  const [minZThreshold, setMinZThreshold] = useState<number>(2.0);
  const [vwzOnly, setVwzOnly] = useState<boolean>(false);
  const [selectedRecId, setSelectedRecId] = useState<string | null>(null);
  const [showAllActiveZones, setShowAllActiveZones] = useState(false);

  useEffect(() => {
    const id = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => window.clearInterval(id);
  }, []);

  useEffect(() => {
    if (s.sideTab === "sweep" && recSource === "tape" && !s.deepTradesSeeded) {
      void loadDeepTrades();
    }
  }, [s.sideTab, recSource, s.deepTradesSeeded]);

  const st = useMemo(() => {
    if (s.sweepTiming?.ok) return s.sweepTiming;
    const fb = s.sweepRadar?.items?.find((it) => it.sym === s.sym);
    if (!fb) return null;
    return {
      ok: true,
      sym: fb.sym,
      asof_ts: Math.floor(fb.computed_at_ms / 1000),
      computed_at_ms: fb.computed_at_ms,
      spot_price: fb.spot_price,
      bar_sigma_15m_pct: 0.25,
      utc_session_clock_multiplier: fb.utc_session_clock_multiplier,
      hawkes_recent_sweep_intensity: { short_above: 0, long_below: 0 },
      hottest_zone: fb.hottest_zone,
      short_walls_above: fb.short_top ? [fb.short_top] : [],
      long_walls_below: fb.long_top ? [fb.long_top] : [],
      dual_wall_first_passage_race: fb.dual_race,
    };
  }, [s.sweepTiming, s.sweepRadar, s.sym]);
  const race = st?.dual_wall_first_passage_race || null;

  // 1. Candle liquidation sweep records with Z-score > minZ (default > 2.0, W=288 un-winsorized per asset)
  const zSpec = resolveLiqZConfig(s.liqZMode);
  const loadedBarCount = s.data?.candles?.length ?? 0;
  const allCandleSweepRecords = useMemo(() => {
    return extractZScoreSweepRecords(
      s.sym,
      s.data?.candles,
      s.data?.walls,
      minZThreshold,
      zSpec.window,
      s.data?.barMinutes || 15,
      { mode: s.liqZMode },
    );
  }, [s.sym, s.data?.candles, s.data?.walls, s.data?.barMinutes, minZThreshold, s.liqZMode, zSpec.window]);

  const candleSweepRecords = useMemo(() => {
    return allCandleSweepRecords.filter((r) => {
      if (sideFilter !== "all" && r.side !== sideFilter && r.side !== "both") return false;
      if (vwzOnly && !(r.vwzExt !== null && Math.abs(r.vwzExt) >= 1.5)) return false;
      return true;
    });
  }, [allCandleSweepRecords, sideFilter, vwzOnly]);

  const candleRecordStats = useMemo(() => {
    const count = candleSweepRecords.length;
    const shortCnt = candleSweepRecords.filter((r) => r.side === "short" || r.side === "both").length;
    const longCnt = candleSweepRecords.filter((r) => r.side === "long" || r.side === "both").length;
    const peakZ = candleSweepRecords.reduce((m, r) => (r.maxZ > m ? r.maxZ : m), 0);
    const totalUsd = candleSweepRecords.reduce((acc, r) => acc + r.totalUsd, 0);
    const fwdVals = candleSweepRecords.map((r) => r.fwd4Pct).filter((v): v is number => v !== null && Number.isFinite(v));
    const avgFwd4 = fwdVals.length > 0 ? fwdVals.reduce((a, b) => a + b, 0) / fwdVals.length : null;
    return { count, shortCnt, longCnt, peakZ, totalUsd, avgFwd4 };
  }, [candleSweepRecords]);

  // 2. Deep-trade aggressive tape sweeps with zScore > minZ
  const tapeSweepRecords = useMemo(() => {
    const events = s.deepTrades || [];
    return events
      .filter((ev) => {
        if (!(Number(ev.zScore) > minZThreshold)) return false;
        if (sideFilter === "short" && ev.side !== "buy") return false;
        if (sideFilter === "long" && ev.side !== "sell") return false;
        return ev.tag === "SWEEP" || Number(ev.zScore) > minZThreshold;
      })
      .sort((a, b) => b.t - a.t || b.zScore - a.zScore);
  }, [s.deepTrades, minZThreshold, sideFilter]);

  // 3. Cross-asset Z > 2 liquidation sweeps (active watches + confirmed spike signals)
  const universeSweepRecords = useMemo(() => {
    const map = new Map<string, {
      id: string;
      sym: string;
      side: "short" | "long";
      spikeAt: number;
      zScore: number;
      liquidationUsd: number;
      spikeHigh: number;
      spikeLow: number;
      tier?: string;
      confirmed: boolean;
    }>();

    for (const sig of s.tradeSpikeSignals || []) {
      const z = Number(sig.zScore ?? 0);
      if (!(z > minZThreshold)) continue;
      if (sideFilter !== "all" && sig.side !== sideFilter) continue;
      map.set(sig.id, {
        id: sig.id,
        sym: sig.sym,
        side: sig.side,
        spikeAt: sig.spikeAt,
        zScore: z,
        liquidationUsd: sig.liquidationUsd,
        spikeHigh: sig.spikeHigh,
        spikeLow: sig.spikeLow,
        tier: sig.tier,
        confirmed: true,
      });
    }

    for (const w of s.tradeSpikeWatches || []) {
      const z = Number(w.zScore ?? 0);
      if (!(z > minZThreshold)) continue;
      if (sideFilter !== "all" && w.side !== sideFilter) continue;
      const id = `${w.sym}:${w.side}:${w.spikeAt}`;
      if (map.has(id)) continue;
      map.set(id, {
        id,
        sym: w.sym,
        side: w.side,
        spikeAt: w.spikeAt,
        zScore: z,
        liquidationUsd: w.liquidationUsd,
        spikeHigh: w.spikeHigh,
        spikeLow: w.spikeLow,
        confirmed: false,
      });
    }

    return [...map.values()].sort((a, b) => b.spikeAt - a.spikeAt || b.zScore - a.zScore);
  }, [s.tradeSpikeSignals, s.tradeSpikeWatches, minZThreshold, sideFilter]);

  const activeZones = useMemo(() => {
    if (!st?.ok) return [];
    const perSide = showAllActiveZones ? 3 : 1;
    const rankRem = (z: SweepZonePrediction) =>
      computeLiveZoneCountdownSec(z, st.computed_at_ms, st.spot_price, s.livePrice, s.sweepTimerMode, nowMs);
    const sSorted = [...(st.short_walls_above || [])].sort((a, b) => rankRem(a) - rankRem(b)).slice(0, perSide);
    const lSorted = [...(st.long_walls_below || [])].sort((a, b) => rankRem(a) - rankRem(b)).slice(0, perSide);
    return [...sSorted, ...lSorted].sort((a, b) => rankRem(a) - rankRem(b));
  }, [st, s.livePrice, s.sweepTimerMode, nowMs, showAllActiveZones]);

  const sortedRadarItems = useMemo(() => {
    const raw = s.sweepRadar?.items || [];
    return [...raw].sort((a, b) => {
      const liveA = a.sym === s.sym ? s.livePrice : null;
      const liveB = b.sym === s.sym ? s.livePrice : null;
      const ra = computeLiveZoneCountdownSec(a.hottest_zone, a.computed_at_ms, a.spot_price, liveA, s.sweepTimerMode, nowMs);
      const rb = computeLiveZoneCountdownSec(b.hottest_zone, b.computed_at_ms, b.spot_price, liveB, s.sweepTimerMode, nowMs);
      return ra - rb;
    });
  }, [s.sweepRadar, s.sym, s.livePrice, s.sweepTimerMode, nowMs]);

  const handlePinZone = (z: SweepZonePrediction) => {
    const key = makeLevelKey(s.sym, z.side, z.wall_price);
    const pfx = isFxSym(s.sym) ? "" : "$";
    s.pinLevel(
      key,
      z.wall_price,
      z.side,
      `${z.side.toUpperCase()} SWEEP ZONE (${pfx}${fmtPx(z.zone_low, s.data?.priceStep, s.data?.priceDecimals)}–${pfx}${fmtPx(z.zone_high, s.data?.priceStep, s.data?.priceDecimals)})`,
      z.zone_usd,
      [s.tf.toUpperCase()],
    );
    chartCtrl.current?.redraw();
  };

  const handleSelectCandleRecord = (rec: SweepZRecord) => {
    setSelectedRecId(rec.id);
    const barSec = Math.max(60, Number(s.data?.barMinutes || 15) * 60);
    chartCtrl.current?.focusRange(rec.ts - 24 * barSec, rec.ts + 24 * barSec);
    useTerminalStore.setState({ hoverIdx: rec.barIdx });
  };

  const exportRecordsCsv = () => {
    const rows: string[] = [];
    if (recSource === "candles") {
      rows.push("utc,sym,side,maxZ,longZ,shortZ,totalZ,vwzExt,usedWindow,liqZMode,longUsd,shortUsd,totalUsd,open,high,low,close,fwd4Pct,wallReaction,wallPrice");
      for (const r of candleSweepRecords) {
        rows.push([
          r.utc, r.sym, r.side, r.maxZ, r.longZ, r.shortZ, r.totalZ,
          r.vwzExt ?? "", r.usedWindow, r.liqZMode,
          r.longUsd.toFixed(2), r.shortUsd.toFixed(2), r.totalUsd.toFixed(2),
          r.open, r.high, r.low, r.close,
          r.fwd4Pct ?? "", r.wallReaction ?? "", r.wallPrice ?? "",
        ].join(","));
      }
    } else if (recSource === "tape") {
      rows.push("utc,sym,venue,side,tag,zScore,clipMult,spanBps,price,usd");
      for (const ev of tapeSweepRecords) {
        rows.push([
          new Date(ev.t).toISOString(), ev.sym, ev.venue, ev.side, ev.tag,
          ev.zScore, ev.clipMult, ev.spanBps, ev.price, ev.usd,
        ].join(","));
      }
    } else {
      rows.push("utc,sym,side,zScore,liquidationUsd,spikeLow,spikeHigh,status,tier");
      for (const u of universeSweepRecords) {
        rows.push([
          new Date(u.spikeAt * 1000).toISOString(), u.sym, u.side, u.zScore,
          u.liquidationUsd.toFixed(2), u.spikeLow, u.spikeHigh,
          u.confirmed ? "CONFIRMED" : "WATCH", u.tier ?? "",
        ].join(","));
      }
    }
    const blob = new Blob([rows.join("\n")], { type: "text/csv;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `${s.sym}_sweep_${recSource}_zgt${minZThreshold}.csv`;
    a.click();
    URL.revokeObjectURL(url);
  };

  const requestOsNotifications = async () => {
    if (typeof Notification === "undefined") return;
    try {
      const res = await Notification.requestPermission();
      setNotifPerm(res);
    } catch {}
  };

  const showRecords = subView === "all" || subView === "records";
  const showRadar = subView === "all" || subView === "radar";

  return (
    <div id="sweepRadarSection" className="flex flex-col flex-1 min-h-0 overflow-hidden">
      {/* Controls Strip: Hands-Free Alert Watch + Sub-View + Countdown Mode */}
      <div className="px-2.5 py-1.5 border-b border-white/[0.06] bg-[#0a0d13] space-y-1.5 shrink-0">
        <div className="flex items-center justify-between gap-1.5">
          <div className="flex items-center gap-1.5">
            <button
              id="sweepAlertToggleBtn"
              onClick={() => {
                const next = !s.sweepAlertsOn;
                try { localStorage.setItem("sweepAlertsOn", next ? "1" : "0"); } catch {}
                s.setFilterState({ sweepAlertsOn: next });
              }}
              className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-md text-[10px] font-semibold border transition ${
                s.sweepAlertsOn
                  ? "bg-amber-500/15 text-amber-200 border-amber-400/35"
                  : "bg-white/[0.03] text-[#8b94a8] border-white/[0.08]"
              }`}
              title="Hands-Free Alert when any tracked asset heatmap zone approaches sweep window"
            >
              {s.sweepAlertsOn ? <Bell className="w-3 h-3 text-amber-300" /> : <BellOff className="w-3 h-3" />}
              <span>Alert {s.sweepAlertsOn ? "ON" : "OFF"}</span>
            </button>

            <div className="inline-flex rounded-md bg-[#080a0f] p-0.5 border border-white/[0.07] text-[9.5px] font-mono">
              {([15, 30, 60] as const).map((m) => (
                <button
                  key={m}
                  onClick={() => {
                    try { localStorage.setItem("sweepAlertLeadMin", String(m)); } catch {}
                    s.setFilterState({ sweepAlertLeadMin: m });
                  }}
                  className={`px-1.5 py-0.5 rounded font-semibold transition ${
                    s.sweepAlertLeadMin === m ? "bg-white/[0.12] text-white" : "text-[#646e82] hover:text-[#f1f3f8]"
                  }`}
                  title={`Trigger pre-sweep alert when reverse timer drops below ${m} minutes`}
                >
                  &lt;{m}m
                </button>
              ))}
            </div>
          </div>

          <div className="flex items-center gap-1">
            <button
              onClick={() => playSweepRadarChime("warning", "short", true, true)}
              className="p-1 rounded bg-white/[0.04] hover:bg-white/[0.09] text-[#8b94a8] hover:text-white border border-white/[0.07]"
              title="Test Sweep Radar Audio Chime"
            >
              <Volume2 className="w-3 h-3" />
            </button>
            <button
              onClick={() => { void loadSweepTiming(); void loadSweepRadar(); void loadDeepTrades(); }}
              className="p-1 rounded bg-white/[0.04] hover:bg-white/[0.09] text-[#8b94a8] hover:text-white border border-white/[0.07]"
              title="Refresh Live Sweep Hazard, Deep Tape & Multi-Asset Radar"
            >
              <RefreshCw className={`w-3 h-3 ${s.sweepRadarLoading ? "animate-spin" : ""}`} />
            </button>
          </div>
        </div>

        {/* View Mode + ETA Mode */}
        <div className="flex items-center justify-between gap-1.5 text-[9.5px] flex-wrap">
          <div className="inline-flex rounded-md bg-[#080a0f] p-0.5 border border-white/[0.07]">
            {([
              { id: "all", label: "All" },
              { id: "records", label: `Records (${candleRecordStats.count})` },
              { id: "radar", label: "Radar" },
            ] as const).map((vm) => (
              <button
                key={vm.id}
                id={`sweepView_${vm.id}`}
                onClick={() => setSubView(vm.id)}
                className={`px-2 py-0.5 rounded font-semibold transition ${
                  subView === vm.id
                    ? "bg-white/[0.11] text-white"
                    : "text-[#8b94a8] hover:text-[#f1f3f8]"
                }`}
              >
                {vm.label}
              </button>
            ))}
          </div>

          <div className="inline-flex rounded-md bg-[#080a0f] p-0.5 border border-white/[0.07]">
            <button
              onClick={() => {
                try { localStorage.setItem("sweepTimerMode", "median"); } catch {}
                s.setFilterState({ sweepTimerMode: "median" });
              }}
              className={`px-1.5 py-0.5 rounded font-semibold ${
                s.sweepTimerMode === "median" ? "bg-white/[0.11] text-white" : "text-[#646e82]"
              }`}
              title="50% Median Survival ETA Countdown"
            >
              P50
            </button>
            <button
              onClick={() => {
                try { localStorage.setItem("sweepTimerMode", "danger"); } catch {}
                s.setFilterState({ sweepTimerMode: "danger" });
              }}
              className={`px-1.5 py-0.5 rounded font-semibold ${
                s.sweepTimerMode === "danger" ? "bg-white/[0.11] text-white" : "text-[#646e82]"
              }`}
              title="Early 25th-Percentile Danger Window Countdown"
            >
              P25
            </button>
          </div>
        </div>

        {notifPerm === "default" && (
          <div className="flex justify-end">
            <button
              onClick={() => void requestOsNotifications()}
              className="px-1.5 py-0.5 rounded bg-white/[0.05] hover:bg-white/[0.10] text-[#cbd5e1] border border-white/[0.08] font-semibold text-[9px]"
            >
              + Enable OS Popups
            </button>
          </div>
        )}
      </div>

      {/* Scrollable Body */}
      <div className="flex-1 min-h-0 overflow-y-auto px-2.5 py-2 space-y-3">
        {/* SECTION A: HISTORICAL & LIVE SWEEP RECORDS (Z-SCORE > 2) */}
        {showRecords && (
          <div id="sweepZRecordsSection" className="space-y-2">
            <div className="flex items-center justify-between gap-1">
              <div className="flex items-center gap-1.5">
                <Zap className="w-3 h-3 text-amber-400/90" />
                <span className="text-[10px] font-bold text-[#cbd5e1] uppercase tracking-wider">
                  Sweep Records (Z &gt; {minZThreshold.toFixed(1)}σ)
                </span>
              </div>
              <button
                id="exportSweepZCsvBtn"
                onClick={exportRecordsCsv}
                className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded bg-white/[0.04] hover:bg-white/[0.09] text-[#cbd5e1] border border-white/[0.08] text-[9px] font-semibold"
                title="Download filtered Z > 2 sweep records as CSV"
              >
                <Download className="w-2.5 h-2.5" />
                <span>CSV</span>
              </button>
            </div>

            {/* Source & Filter Controls */}
            <div className="flex items-center justify-between gap-1 flex-wrap">
              <div className="inline-flex rounded-md bg-[#080a0f] p-0.5 border border-white/[0.07] text-[9px] font-mono">
                <button
                  id="sweepRecSrcCandles"
                  onClick={() => setRecSource("candles")}
                  className={`px-1.5 py-0.5 rounded font-semibold ${
                    recSource === "candles" ? "bg-white/[0.11] text-white" : "text-[#8b94a8] hover:text-white"
                  }`}
                >
                  {s.sym} Bars ({candleSweepRecords.length})
                </button>
                <button
                  id="sweepRecSrcTape"
                  onClick={() => setRecSource("tape")}
                  className={`px-1.5 py-0.5 rounded font-semibold ${
                    recSource === "tape" ? "bg-white/[0.11] text-white" : "text-[#8b94a8] hover:text-white"
                  }`}
                >
                  Tape ({tapeSweepRecords.length})
                </button>
                <button
                  id="sweepRecSrcUniverse"
                  onClick={() => setRecSource("universe")}
                  className={`px-1.5 py-0.5 rounded font-semibold ${
                    recSource === "universe" ? "bg-white/[0.11] text-white" : "text-[#8b94a8] hover:text-white"
                  }`}
                >
                  Mkts ({universeSweepRecords.length})
                </button>
              </div>

              <div className="flex items-center gap-1 text-[9px] font-mono">
                <div className="inline-flex rounded-md bg-[#080a0f] p-0.5 border border-white/[0.07]">
                  {([
                    { id: "all", lbl: "ALL" },
                    { id: "short", lbl: "S↑" },
                    { id: "long", lbl: "L↓" },
                  ] as const).map((sf) => (
                    <button
                      key={sf.id}
                      onClick={() => setSideFilter(sf.id)}
                      className={`px-1.5 py-0.5 rounded font-semibold ${
                        sideFilter === sf.id ? "bg-white/[0.12] text-white" : "text-[#646e82] hover:text-white"
                      }`}
                    >
                      {sf.lbl}
                    </button>
                  ))}
                </div>
                <div className="inline-flex rounded-md bg-[#080a0f] p-0.5 border border-white/[0.07]">
                  {([2.0, 2.5, 3.0] as const).map((zt) => (
                    <button
                      key={zt}
                      onClick={() => setMinZThreshold(zt)}
                      className={`px-1.5 py-0.5 rounded font-semibold ${
                        minZThreshold === zt ? "bg-white/[0.12] text-white" : "text-[#646e82] hover:text-white"
                      }`}
                    >
                      {zt === 2.0 ? ">2σ" : `≥${zt.toFixed(1)}σ`}
                    </button>
                  ))}
                </div>
              </div>
            </div>

            {/* Individual-Asset Lookback Window & Extension Filters */}
            {recSource !== "tape" && (
              <div className="flex items-center justify-between gap-1 flex-wrap text-[9px] font-mono">
                <div className="inline-flex rounded-md bg-[#080a0f] p-0.5 border border-white/[0.07]" title="Individual per-asset liquidation Z lookback & normalization mode">
                  {(["w288_unwin", "w672_unwin", "dual_unwin", "w96_win90"] as const).map((mKey: LiqZMode) => {
                    const spec = LIQ_Z_MODES[mKey];
                    const active = s.liqZMode === mKey;
                    const tip =
                      mKey === "w288_unwin"
                        ? "Default 288-bar un-winsorized posmed log1p Z (posmed288; 3d on 15m, 6d on 30m) — best all-expense OOS Net R & Calmar"
                        : mKey === "w672_unwin"
                          ? "672-bar un-winsorized individual-asset log1p Z (7d on 15m, 14d on 30m) — 97%-100% >=p95 cascade recall"
                          : mKey === "dual_unwin"
                            ? "Dual max(Z_288u, Z_672u) un-winsorized lookback"
                            : "Legacy 96-bar p90-winsorized log1p Z";
                    return (
                      <button
                        key={mKey}
                        id={`liqZMode_${mKey}`}
                        onClick={() => s.setFilterState({ liqZMode: mKey })}
                        title={tip}
                        className={`px-1.5 py-0.5 rounded font-semibold transition ${
                          active
                            ? "bg-white/[0.12] text-white"
                            : "text-[#646e82] hover:text-[#f1f3f8]"
                        }`}
                      >
                        {spec.shortLabel}
                      </button>
                    );
                  })}
                </div>
                {recSource === "candles" ? (
                  <button
                    id="sweepVwzFilterBtn"
                    onClick={() => setVwzOnly((v) => !v)}
                    title="Filter to per-asset stretched closes (|48-bar VWAP Z| >= 1.5σ)"
                    className={`px-1.5 py-0.5 rounded font-semibold border transition ${
                      vwzOnly
                        ? "bg-violet-500/20 text-violet-200 border-violet-400/40"
                        : "bg-[#080a0f] text-[#8b94a8] border-white/[0.07] hover:text-white"
                    }`}
                  >
                    |VWZ|≥1.5
                  </button>
                ) : (
                  <span className="text-[8.5px] text-[#646e82]" title="Cross-market scan runs on 30m liquidation bars using the selected lookback">
                    30m · {zSpec.badgeLabel}
                  </span>
                )}
              </div>
            )}

            {recSource === "candles" && loadedBarCount > 0 && loadedBarCount < (zSpec.secondaryWindow ?? zSpec.window) && (
              <div className="flex items-center justify-between gap-2 px-2 py-1 rounded bg-amber-500/10 border border-amber-400/25 text-[9px] font-mono text-amber-200">
                <span>
                  Loaded {loadedBarCount} bars ({s.win}) &lt; {zSpec.secondaryWindow ?? zSpec.window}b lookback
                </span>
                <button
                  id="sweepLoadLongerWinBtn"
                  onClick={() => s.setWin((zSpec.secondaryWindow ?? zSpec.window) >= 672 ? "30d" : "7d")}
                  className="px-1.5 py-0.5 rounded bg-amber-500/25 hover:bg-amber-500/35 text-amber-100 font-bold border border-amber-400/40 shrink-0"
                >
                  Load {(zSpec.secondaryWindow ?? zSpec.window) >= 672 ? "30d" : "7d"}
                </button>
              </div>
            )}

            {/* Candle Z > 2 Summary Metrics */}
            {recSource === "candles" && (
              <div className="grid grid-cols-4 divide-x divide-white/[0.06] text-center font-mono text-[9.5px] tab-num bg-[#12161f] py-1.5 rounded-lg border border-white/[0.07]">
                <div>
                  <div className="text-[8px] text-[#646e82] uppercase">Z&gt;{minZThreshold.toFixed(1)}</div>
                  <div className="font-semibold text-[#f1f3f8]">{candleRecordStats.count}</div>
                </div>
                <div>
                  <div className="text-[8px] text-[#646e82] uppercase">S↑ / L↓</div>
                  <div className="font-semibold">
                    <span className="tone-up">{candleRecordStats.shortCnt}</span>
                    <span className="text-[#646e82]">/</span>
                    <span className="tone-down">{candleRecordStats.longCnt}</span>
                  </div>
                </div>
                <div>
                  <div className="text-[8px] text-[#646e82] uppercase">Peak Z</div>
                  <div className="font-semibold text-amber-300">
                    {candleRecordStats.peakZ > 0 ? `+${candleRecordStats.peakZ.toFixed(2)}σ` : "—"}
                  </div>
                </div>
                <div>
                  <div className="text-[8px] text-[#646e82] uppercase">Avg +4B</div>
                  <div className={`font-semibold ${
                    candleRecordStats.avgFwd4 == null
                      ? "text-[#646e82]"
                      : candleRecordStats.avgFwd4 >= 0
                        ? "tone-up"
                        : "tone-down"
                  }`}>
                    {candleRecordStats.avgFwd4 == null
                      ? "—"
                      : `${candleRecordStats.avgFwd4 >= 0 ? "+" : ""}${candleRecordStats.avgFwd4.toFixed(2)}%`}
                  </div>
                </div>
              </div>
            )}

            {/* Records List */}
            {recSource === "candles" ? (
              candleSweepRecords.length === 0 ? (
                <div className="py-4 text-center text-[10.5px] text-[#646e82] bg-[#12161f]/60 rounded-lg border border-white/[0.06]">
                  No {s.sym} candles with liquidation Z-score &gt; {minZThreshold.toFixed(1)}σ in loaded window ({s.win}/{s.tf}).
                </div>
              ) : (
                <div className={`${subView === "records" ? "max-h-[580px]" : "max-h-[300px]"} overflow-y-auto space-y-1.5 pr-0.5`}>
                  {candleSweepRecords.map((r) => {
                    const isShort = r.side === "short";
                    const isBoth = r.side === "both";
                    const reactBadge = shortReactionLabel(r.wallReaction);
                    const isSel = selectedRecId === r.id;
                    return (
                      <button
                        key={r.id}
                        onClick={() => handleSelectCandleRecord(r)}
                        className={`w-full text-left px-2.5 py-2 rounded-lg border border-l-2 transition-colors space-y-1 cursor-pointer ${
                          isSel
                            ? "bg-[#1a202e] border-white/20 border-l-amber-400"
                            : isShort
                              ? "bg-[#12161f] border-white/[0.06] border-l-[#089981] hover:bg-[#171c28] hover:border-white/[0.14]"
                              : isBoth
                                ? "bg-[#12161f] border-white/[0.06] border-l-amber-400 hover:bg-[#171c28] hover:border-white/[0.14]"
                                : "bg-[#12161f] border-white/[0.06] border-l-[#f23645] hover:bg-[#171c28] hover:border-white/[0.14]"
                        }`}
                        title="Click to jump chart to this Z > 2 sweep candle"
                      >
                        <div className="flex items-center justify-between gap-1.5">
                          <div className="flex items-center gap-1.5 min-w-0">
                            <span className="font-mono text-[9.5px] text-[#8b94a8] shrink-0">{r.utc}</span>
                            <span className={`px-1 py-[0.5px] rounded text-[8.5px] font-bold ${
                              isBoth
                                ? "bg-amber-500/15 text-amber-200"
                                : isShort
                                  ? "bg-[#089981]/18 tone-up"
                                  : "bg-[#f23645]/18 tone-down"
                            }`}>
                              {isBoth ? "BOTH ⇅" : isShort ? "SHORT ↑" : "LONG ↓"}
                            </span>
                            {reactBadge && (
                              <span className="px-1 py-[0.5px] rounded text-[8px] font-mono font-semibold bg-white/[0.06] text-[#cbd5e1]">
                                {reactBadge}
                              </span>
                            )}
                            {r.vwzExt !== null && (
                              <span
                                className={`px-1 py-[0.5px] rounded text-[8px] font-mono font-semibold border ${
                                  Math.abs(r.vwzExt) >= 1.5
                                    ? "bg-violet-500/15 text-violet-200 border-violet-400/35"
                                    : "bg-white/[0.03] text-[#8b94a8] border-white/[0.07]"
                                }`}
                                title="Causal per-asset 48-bar VWAP Z-score at spike close"
                              >
                                VWZ {r.vwzExt >= 0 ? "+" : ""}{r.vwzExt.toFixed(1)}
                              </span>
                            )}
                          </div>
                          <div className="flex items-center gap-1.5 shrink-0 font-mono">
                            <span className={`px-1.5 py-[0.5px] rounded text-[9px] font-bold border ${zBadgeClass(r.maxZ)}`}>
                              Z +{r.maxZ.toFixed(2)}σ
                            </span>
                            {r.fwd4Pct !== null && (
                              <span className={`text-[9.5px] font-bold tab-num ${r.fwd4Pct >= 0 ? "tone-up" : "tone-down"}`}>
                                {r.fwd4Pct >= 0 ? "+" : ""}{r.fwd4Pct.toFixed(2)}%
                              </span>
                            )}
                          </div>
                        </div>

                        <div className="flex items-center justify-between text-[9px] font-mono text-[#8b94a8] tab-num">
                          <span>
                            <span className="text-[#f1f3f8] font-medium">{isFxSym(r.sym) ? "" : "$"}{fmtPx(r.close, s.data?.priceStep, s.data?.priceDecimals)}</span>
                            <span className="text-[#646e82]"> · {fmtPx(r.low, s.data?.priceStep, s.data?.priceDecimals)}–{fmtPx(r.high, s.data?.priceStep, s.data?.priceDecimals)}</span>
                          </span>
                          <span>
                            <span className="text-[#646e82]">L</span>{r.longZ.toFixed(1)}
                            <span className="text-[#646e82]">/S</span>{r.shortZ.toFixed(1)}
                            <span className="text-[#e2e8f0] font-semibold ml-1.5">{fmtUsd(r.totalUsd)}</span>
                          </span>
                        </div>
                      </button>
                    );
                  })}
                </div>
              )
            ) : recSource === "tape" ? (
              tapeSweepRecords.length === 0 ? (
                <div className="py-4 text-center text-[10.5px] text-[#646e82] bg-[#12161f]/60 rounded-lg border border-white/[0.06]">
                  No aggressive deep-trade sweep prints with Z &gt; {minZThreshold.toFixed(1)}σ on {s.sym} yet.
                </div>
              ) : (
                <div className={`${subView === "records" ? "max-h-[580px]" : "max-h-[300px]"} overflow-y-auto space-y-1.5 pr-0.5`}>
                  {tapeSweepRecords.map((ev) => {
                    const isBuy = ev.side === "buy";
                    const tStr = new Date(ev.t).toISOString().slice(11, 19);
                    return (
                      <div
                        key={ev.id}
                        onClick={() => {
                          s.pinLevel(`tape:${ev.id}`, ev.price, isBuy ? "short" : "long", `${ev.tag} Z+${ev.zScore}`, ev.usd, ["TAPE"]);
                          chartCtrl.current?.redraw();
                        }}
                        className={`px-2.5 py-2 rounded-lg bg-[#12161f] border border-white/[0.06] border-l-2 ${
                          isBuy ? "border-l-[#089981]" : "border-l-[#f23645]"
                        } hover:bg-[#171c28] hover:border-white/[0.14] cursor-pointer space-y-1 transition-colors`}
                        title="Click to pin this Z > 2 aggressive tape sweep price on chart"
                      >
                        <div className="flex items-center justify-between gap-1 font-mono text-[9.5px]">
                          <div className="flex items-center gap-1.5">
                            <span className="text-[#8b94a8]">{tStr}</span>
                            <span className={`px-1 py-[0.5px] rounded text-[8.5px] font-bold ${
                              isBuy ? "bg-[#089981]/18 tone-up" : "bg-[#f23645]/18 tone-down"
                            }`}>
                              {isBuy ? "BUY" : "SELL"} {ev.tag}
                            </span>
                            <span className="text-[#cbd5e1]">{ev.venue.toUpperCase()}</span>
                          </div>
                          <span className={`px-1.5 py-[0.5px] rounded text-[9px] font-bold border ${zBadgeClass(ev.zScore)}`}>
                            Z +{ev.zScore.toFixed(2)}σ
                          </span>
                        </div>
                        <div className="flex items-center justify-between text-[9px] font-mono text-[#8b94a8] tab-num">
                          <span className="text-[#f1f3f8]">{isFxSym(ev.sym) ? "" : "$"}{fmtPx(ev.price, s.data?.priceStep, s.data?.priceDecimals)} · {ev.ticksCount}t · {ev.spanBps.toFixed(1)}bps</span>
                          <span className="font-semibold text-[#e2e8f0]">{fmtUsd(ev.usd)} ({ev.clipMult}x)</span>
                        </div>
                      </div>
                    );
                  })}
                </div>
              )
            ) : (
              universeSweepRecords.length === 0 ? (
                <div className="py-4 text-center text-[10.5px] text-[#646e82] bg-[#12161f]/60 rounded-lg border border-white/[0.06]">
                  No cross-asset liquidation sweep spikes with Z &gt; {minZThreshold.toFixed(1)}σ recorded yet.
                </div>
              ) : (
                <div className={`${subView === "records" ? "max-h-[580px]" : "max-h-[300px]"} overflow-y-auto space-y-1.5 pr-0.5`}>
                  {universeSweepRecords.map((u) => {
                    const isShort = u.side === "short";
                    const utc = new Date(u.spikeAt * 1000).toISOString().slice(5, 16).replace("T", " ");
                    return (
                      <button
                        key={u.id}
                        onClick={() => {
                          if (u.sym !== s.sym) {
                            s.setSym(u.sym);
                          } else {
                            const barSec = Math.max(60, Number(s.data?.barMinutes || 15) * 60);
                            chartCtrl.current?.focusRange(u.spikeAt - 24 * barSec, u.spikeAt + 24 * barSec);
                          }
                        }}
                        className={`w-full text-left px-2.5 py-2 rounded-lg bg-[#12161f] border border-white/[0.06] border-l-2 ${
                          isShort ? "border-l-[#089981]" : "border-l-[#f23645]"
                        } hover:bg-[#171c28] hover:border-white/[0.14] cursor-pointer space-y-1 transition-colors`}
                      >
                        <div className="flex items-center justify-between gap-1 font-mono text-[9.5px]">
                          <div className="flex items-center gap-1.5">
                            <span className="font-bold text-[#f1f3f8]">{u.sym}</span>
                            <span className={`px-1 py-[0.5px] rounded text-[8.5px] font-bold ${
                              isShort ? "bg-[#089981]/18 tone-up" : "bg-[#f23645]/18 tone-down"
                            }`}>
                              {isShort ? "SHORT ↑" : "LONG ↓"}
                            </span>
                            <span className={`px-1 py-[0.5px] rounded text-[8px] font-semibold ${
                              u.confirmed ? "bg-amber-500/15 text-amber-200" : "bg-white/[0.06] text-[#8b94a8]"
                            }`}>
                              {u.confirmed ? `CONF${u.tier ? `-${u.tier}` : ""}` : "WATCH"}
                            </span>
                          </div>
                          <span className={`px-1.5 py-[0.5px] rounded text-[9px] font-bold border ${zBadgeClass(u.zScore)}`}>
                            Z +{u.zScore.toFixed(2)}σ
                          </span>
                        </div>
                        <div className="flex items-center justify-between text-[9px] font-mono text-[#8b94a8] tab-num">
                          <span>30m · {zSpec.badgeLabel} · {utc} UTC · {fmtPx(u.spikeLow)}–{fmtPx(u.spikeHigh)}</span>
                          <span className="font-semibold text-[#e2e8f0]">{fmtUsd(u.liquidationUsd)}</span>
                        </div>
                      </button>
                    );
                  })}
                </div>
              )
            )}
          </div>
        )}

        {/* SECTION B: PREDICTED SWEEP TIMERS & MULTI-CLASS RADAR */}
        {showRadar && (
          <>
            {/* Dual-Wall First-Passage Winner Bar */}
            {race && (
              <div className="p-2.5 rounded-lg bg-[#12161f] border border-white/[0.07] space-y-1.5">
                <div className="flex items-center justify-between text-[9.5px] font-semibold">
                  <span className="tone-up">
                    SHORT ABOVE 1ST {Math.round(race.forensic_short_first_prob * 100)}%
                  </span>
                  <span className="text-[#646e82] font-mono text-[8.5px]">FIRST-SWEEP RACE</span>
                  <span className="tone-down">
                    LONG BELOW 1ST {Math.round(race.forensic_long_first_prob * 100)}%
                  </span>
                </div>
                <div className="w-full h-1.5 rounded-full bg-[#f23645]/30 overflow-hidden flex">
                  <div
                    className="h-full bg-[#089981] transition-all duration-500"
                    style={{ width: `${Math.round(race.forensic_short_first_prob * 100)}%` }}
                  />
                </div>
                <div className="flex items-center justify-between text-[9px] font-mono text-[#8b94a8]">
                  <span>Top {isFxSym(s.sym) ? "" : "$"}{fmtPx(race.short_wall_price, s.data?.priceStep, s.data?.priceDecimals)}</span>
                  <span>Clock {st?.utc_session_clock_multiplier?.toFixed(2) || "1.00"}x</span>
                  <span>Bot {isFxSym(s.sym) ? "" : "$"}{fmtPx(race.long_wall_price, s.data?.priceStep, s.data?.priceDecimals)}</span>
                </div>
              </div>
            )}

            {/* Active Asset Heatmap Sweep Zone Reverse Timers */}
            <div className="space-y-1.5">
              <div className="flex items-center justify-between text-[10px] font-bold text-[#9db0d1] uppercase tracking-wider">
                <span>{s.sym} Zone Timers</span>
                <div className="flex items-center gap-1 normal-case">
                  <button
                    onClick={() => setShowAllActiveZones((v) => !v)}
                    className="px-1.5 py-0.5 rounded text-[9px] font-mono bg-white/[0.04] hover:bg-white/[0.09] text-[#9db0d1] border border-white/10"
                  >
                    {showAllActiveZones ? "Top 2" : "+Depth"}
                  </button>
                  <button
                    onClick={() => s.toggleFlag("showSweepTimers")}
                    className={`px-1.5 py-0.5 rounded text-[9px] font-mono border ${
                      s.showSweepTimers
                        ? "bg-cyan-400/15 text-cyan-200 border-cyan-400/35"
                        : "bg-white/[0.04] text-[#64789c] border-white/10"
                    }`}
                  >
                    Canvas {s.showSweepTimers ? "ON" : "OFF"}
                  </button>
                </div>
              </div>

              {!st?.ok ? (
                <div className="py-4 text-center text-[11px] text-[#64789c]">
                  Calculating causal survival hazard for {s.sym} heatmap zones...
                </div>
              ) : activeZones.length === 0 ? (
                <div className="py-3 text-center text-[10.5px] text-[#64789c]">
                  No active liquidation clusters within 6.5% of spot.
                </div>
              ) : (
                activeZones.map((z) => {
                  const remSec = computeLiveZoneCountdownSec(
                    z,
                    st.computed_at_ms,
                    st.spot_price,
                    s.livePrice,
                    s.sweepTimerMode,
                    nowMs,
                  );
                  const cdStr = fmtReverseTimer(remSec);
                  const targetUtc = new Date(nowMs + remSec * 1000).toISOString().slice(11, 16) + " UTC";
                  const badge = regimeBadgeStyle(z.hazard_regime, remSec);
                  const isShort = z.side === "short";

                  return (
                    <div
                      key={`${z.side}:${z.wall_price}`}
                      onClick={() => handlePinZone(z)}
                      className={`p-2.5 rounded-lg border border-l-2 cursor-pointer transition-colors hover:bg-[#171c28] space-y-1.5 ${
                        remSec <= 1800
                          ? "bg-[#161a24] border-white/[0.12] border-l-amber-400"
                          : isShort
                            ? "bg-[#12161f] border-white/[0.06] border-l-[#089981]"
                            : "bg-[#12161f] border-white/[0.06] border-l-[#f23645]"
                      }`}
                      title="Click to pin & highlight this sweep zone on the chart"
                    >
                      <div className="flex items-center justify-between gap-1">
                        <div className="flex items-center gap-1.5 min-w-0">
                          <span className={`px-1.5 py-0.5 rounded text-[9.5px] font-extrabold ${
                            isShort ? "bg-[#00e5a8]/20 text-[#00e5a8]" : "bg-[#ff3b6b]/20 text-[#ff8aa6]"
                          }`}>
                            {isShort ? "SHORT ZONE ↑" : "LONG ZONE ↓"}
                          </span>
                          <span className={`px-1.5 py-0.5 rounded text-[8.5px] font-bold border ${badge.cls}`}>
                            {badge.label}
                          </span>
                        </div>
                        <span className="font-mono text-[10px] font-bold text-amber-300 tab-num">
                          {fmtUsd(z.zone_usd)}
                        </span>
                      </div>

                      {/* Live Reverse Countdown Display */}
                      <div className="flex items-baseline justify-between bg-[#060913]/80 px-2 py-1.5 rounded-lg border border-white/[0.06]">
                        <div className="flex items-center gap-1.5">
                          <Clock className={`w-3.5 h-3.5 ${remSec <= 1800 ? "text-amber-300 animate-pulse" : "text-cyan-300"}`} />
                          <span className={`font-mono text-[14px] font-extrabold tracking-tight tab-num ${
                            remSec === 0 ? "text-amber-300" : remSec <= 1800 ? "text-amber-200" : "text-[#eef4ff]"
                          }`}>
                            {cdStr}
                          </span>
                        </div>
                        <span className="font-mono text-[9.5px] text-[#9db0d1] tab-num">
                          {remSec === 0 ? "In Zone Now!" : `ETA ~${targetUtc}`}
                        </span>
                      </div>

                      {/* Zone Bounds & Distance */}
                      <div className="flex items-center justify-between text-[9.5px] font-mono text-[#cbd5e1] tab-num">
                        <span className="inline-flex items-center gap-1">
                          <Crosshair className="w-2.5 h-2.5 text-sky-300" />
                          <span>{isFxSym(s.sym) ? "" : "$"}{fmtPx(z.zone_low, s.data?.priceStep, s.data?.priceDecimals)}–{isFxSym(s.sym) ? "" : "$"}{fmtPx(z.zone_high, s.data?.priceStep, s.data?.priceDecimals)}</span>
                        </span>
                        <span className="text-[#9db0d1]">
                          {isShort ? "+" : "-"}{z.dist_pct.toFixed(2)}% ({z.barrier_sigma.toFixed(1)}σ)
                        </span>
                      </div>

                      {/* Multi-Horizon Sweep Probability Bar */}
                      <div className="grid grid-cols-4 gap-1 text-center font-mono text-[9px] tab-num pt-0.5">
                        {(["30m", "1h", "2h", "4h"] as const).map((hk) => {
                          const pct = Math.round((z.sweep_prob[hk] || 0) * 100);
                          return (
                            <div key={hk} className="rounded bg-white/[0.04] py-0.5 border border-white/[0.05]">
                              <div className="text-[#64789c] text-[8px]">{hk}</div>
                              <div className={pct >= 50 ? "text-amber-300 font-bold" : pct >= 28 ? "text-cyan-200 font-semibold" : "text-[#9db0d1]"}>
                                {pct}%
                              </div>
                            </div>
                          );
                        })}
                      </div>

                      {z.top_drivers?.length > 0 && (
                        <div className="text-[8.5px] text-[#9db0d1] leading-snug border-t border-white/[0.06] pt-1">
                          {z.top_drivers.slice(0, 2).join(" · ")}
                        </div>
                      )}
                    </div>
                  );
                })
              )}
            </div>

            {/* Multi-Asset Sweep Radar Watchlist */}
            <div className="space-y-1.5 pt-1 border-t border-sky-400/[0.12]">
              <div className="flex items-center justify-between text-[10px] font-bold text-[#9db0d1] uppercase tracking-wider">
                <span>Multi-Class Sweep Radar</span>
                <span className="font-mono text-[9px] text-[#64789c] normal-case">
                  Sorted by shortest ETA
                </span>
              </div>

              <div className="flex flex-wrap gap-1">
                {RADAR_PACK_OPTIONS.map((pk) => {
                  const active = s.sweepRadarPack === pk.id;
                  return (
                    <button
                      key={pk.id}
                      id={`radarPack_${pk.id}`}
                      onClick={() => {
                        try { localStorage.setItem("sweepRadarPack", pk.id); } catch {}
                        s.setFilterState({ sweepRadarPack: pk.id });
                        void loadSweepRadar();
                      }}
                      className={`px-1.5 py-0.5 rounded text-[9px] font-semibold border transition cursor-pointer ${
                        active
                          ? "bg-sky-500/25 text-sky-200 border-sky-400/50"
                          : "bg-white/[0.03] text-[#64789c] border-white/[0.08] hover:text-[#eef4ff]"
                      }`}
                    >
                      {pk.label}
                    </button>
                  );
                })}
              </div>

              {sortedRadarItems.length === 0 ? (
                <div className="py-3 text-center text-[10.5px] text-[#64789c]">
                  {s.sweepRadarLoading ? "Scanning perpetual heatmaps across pack..." : "Click refresh to scan pack assets."}
                </div>
              ) : (
                <div className="space-y-1">
                  {sortedRadarItems.map((item) => {
                    const hz = item.hottest_zone;
                    const liveSp = item.sym === s.sym ? s.livePrice : null;
                    const remSec = computeLiveZoneCountdownSec(
                      hz,
                      item.computed_at_ms,
                      item.spot_price,
                      liveSp,
                      s.sweepTimerMode,
                      nowMs,
                    );
                    const cdStr = fmtReverseTimer(remSec);
                    const isShort = hz.side === "short";
                    const p4 = Math.round((hz.sweep_prob["4h"] || 0) * 100);
                    const activeRow = item.sym === s.sym;

                    return (
                      <button
                        key={item.sym}
                        onClick={() => {
                          if (item.sym !== s.sym) {
                            s.setSym(item.sym);
                          } else {
                            handlePinZone(hz);
                          }
                        }}
                        className={`w-full text-left px-2 py-1.5 rounded-lg border transition flex items-center justify-between gap-2 cursor-pointer ${
                          activeRow
                            ? "bg-sky-500/15 border-sky-400/45"
                            : remSec <= 1800
                              ? "bg-amber-500/[0.08] border-amber-400/35 hover:bg-amber-500/15"
                              : "bg-white/[0.025] border-white/[0.06] hover:bg-white/[0.06]"
                        }`}
                        title={`Switch to ${item.sym} — ${hz.side.toUpperCase()} sweep zone ${isFxSym(item.sym) ? "" : "$"}${fmtPx(hz.zone_low)}–${isFxSym(item.sym) ? "" : "$"}${fmtPx(hz.zone_high)}`}
                      >
                        <div className="min-w-0">
                          <div className="flex items-center gap-1.5">
                            <span className="font-extrabold text-[11px] text-[#eef4ff]">{item.sym}</span>
                            {ASSET_META[item.sym] && ASSET_META[item.sym].assetClass !== "crypto" && (
                              <span className="px-1 py-[0.5px] rounded text-[8px] font-mono bg-sky-500/15 text-sky-300 border border-sky-400/25 uppercase">
                                {ASSET_META[item.sym].assetClass === "forex"
                                  ? "FX"
                                  : ASSET_META[item.sym].assetClass === "commodity"
                                  ? "COMM"
                                  : ASSET_META[item.sym].assetClass === "index"
                                  ? "ETF"
                                  : "EQ"}
                              </span>
                            )}
                            <span className={`px-1 py-[0.5px] rounded text-[8.5px] font-bold ${
                              isShort ? "bg-[#00e5a8]/20 text-[#00e5a8]" : "bg-[#ff3b6b]/20 text-[#ff8aa6]"
                            }`}>
                              {isShort ? "SHORT ↑" : "LONG ↓"}
                            </span>
                            <span className="font-mono text-[9.5px] text-[#9db0d1] tab-num truncate">
                              {isFxSym(item.sym) ? "" : "$"}{fmtPx(hz.wall_price)} ({isShort ? "+" : "-"}{hz.dist_pct.toFixed(2)}%)
                            </span>
                          </div>
                          <div className="font-mono text-[8.5px] text-[#64789c] tab-num">
                            Zone {fmtUsd(hz.zone_usd)} · P(4h) {p4}% · {hz.barrier_sigma.toFixed(1)}σ
                          </div>
                        </div>

                        <div className="text-right shrink-0">
                          <div className={`font-mono text-[11px] font-extrabold tab-num ${
                            remSec === 0 ? "text-amber-300 animate-pulse" : remSec <= 1800 ? "text-amber-200" : "text-cyan-200"
                          }`}>
                            {cdStr}
                          </div>
                          <div className="font-mono text-[8.5px] text-[#64789c]">
                            {hz.hazard_regime.replace("_", " ").slice(0, 12)}
                          </div>
                        </div>
                      </button>
                    );
                  })}
                </div>
              )}
            </div>
          </>
        )}
      </div>
    </div>
  );
});
