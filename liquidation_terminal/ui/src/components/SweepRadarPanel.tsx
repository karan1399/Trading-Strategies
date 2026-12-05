import React, { useEffect, useMemo, useState } from "react";
import { Bell, BellOff, Clock, Crosshair, RefreshCw, Volume2 } from "lucide-react";
import { ChartController } from "../charts/LegendChartEngine";
import { playSweepRadarChime } from "../services/audioAlerts";
import { loadSweepRadar, loadSweepTiming } from "../services/wsManager";
import { useTerminalStore } from "../store/terminalStore";
import { ASSET_META, isFxSym, RADAR_PACK_OPTIONS, SweepZonePrediction } from "../types/terminal";
import {
  computeLiveZoneCountdownSec,
  fmtPx,
  fmtReverseTimer,
  fmtUsd,
  makeLevelKey,
} from "../utils/formatters";

interface Props {
  chartCtrl: React.MutableRefObject<ChartController | null>;
}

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

export const SweepRadarPanel = React.memo(function SweepRadarPanel(props: Props) {
  const { chartCtrl } = props;
  const s = useTerminalStore();
  const [nowMs, setNowMs] = useState(() => Date.now());
  const [notifPerm, setNotifPerm] = useState<string>(() =>
    typeof Notification !== "undefined" ? Notification.permission : "unsupported",
  );

  useEffect(() => {
    const id = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => window.clearInterval(id);
  }, []);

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

  const [showAllActiveZones, setShowAllActiveZones] = useState(false);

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

  const requestOsNotifications = async () => {
    if (typeof Notification === "undefined") return;
    try {
      const res = await Notification.requestPermission();
      setNotifPerm(res);
    } catch {}
  };

  return (
    <div id="sweepRadarSection" className="flex flex-col flex-1 min-h-0 overflow-hidden">
      {/* Controls Strip: Hands-Free Alert Watch + Countdown Mode */}
      <div className="px-2.5 py-2 border-b border-sky-400/[0.12] bg-[#0c1424]/80 space-y-1.5 shrink-0">
        <div className="flex items-center justify-between gap-1.5">
          <div className="flex items-center gap-1.5">
            <button
              id="sweepAlertToggleBtn"
              onClick={() => {
                const next = !s.sweepAlertsOn;
                try { localStorage.setItem("sweepAlertsOn", next ? "1" : "0"); } catch {}
                s.setFilterState({ sweepAlertsOn: next });
              }}
              className={`inline-flex items-center gap-1 px-2 py-0.5 rounded-md text-[10px] font-bold border transition ${
                s.sweepAlertsOn
                  ? "bg-amber-400/20 text-amber-200 border-amber-400/45"
                  : "bg-white/[0.04] text-[#64789c] border-white/10"
              }`}
              title="Hands-Free Alert when any tracked asset heatmap zone approaches sweep window"
            >
              {s.sweepAlertsOn ? <Bell className="w-3 h-3 text-amber-300" /> : <BellOff className="w-3 h-3" />}
              <span>Auto-Alert {s.sweepAlertsOn ? "ON" : "OFF"}</span>
            </button>

            <div className="inline-flex rounded-md bg-[#060913]/85 p-0.5 border border-sky-400/[0.14] text-[9.5px] font-mono">
              {([15, 30, 60] as const).map((m) => (
                <button
                  key={m}
                  onClick={() => {
                    try { localStorage.setItem("sweepAlertLeadMin", String(m)); } catch {}
                    s.setFilterState({ sweepAlertLeadMin: m });
                  }}
                  className={`px-1.5 py-0.5 rounded font-bold ${
                    s.sweepAlertLeadMin === m ? "bg-amber-500 text-[#060913]" : "text-[#64789c] hover:text-[#eef4ff]"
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
              className="p-1 rounded bg-white/[0.05] hover:bg-white/10 text-amber-300 border border-white/10"
              title="Test Sweep Radar Audio Chime"
            >
              <Volume2 className="w-3 h-3" />
            </button>
            <button
              onClick={() => { void loadSweepTiming(); void loadSweepRadar(); }}
              className="p-1 rounded bg-white/[0.05] hover:bg-white/10 text-sky-300 border border-white/10"
              title="Refresh Live Sweep Hazard & Multi-Asset Radar"
            >
              <RefreshCw className={`w-3 h-3 ${s.sweepRadarLoading ? "animate-spin" : ""}`} />
            </button>
          </div>
        </div>

        <div className="flex items-center justify-between gap-1.5 text-[9.5px]">
          <div className="inline-flex rounded-md bg-[#060913]/85 p-0.5 border border-sky-400/[0.14]">
            <button
              onClick={() => {
                try { localStorage.setItem("sweepTimerMode", "median"); } catch {}
                s.setFilterState({ sweepTimerMode: "median" });
              }}
              className={`px-2 py-0.5 rounded font-bold ${
                s.sweepTimerMode === "median" ? "bg-cyan-500/25 text-cyan-200 border border-cyan-400/40" : "text-[#64789c]"
              }`}
              title="50% Median Survival ETA Countdown"
            >
              Median ETA (P50)
            </button>
            <button
              onClick={() => {
                try { localStorage.setItem("sweepTimerMode", "danger"); } catch {}
                s.setFilterState({ sweepTimerMode: "danger" });
              }}
              className={`px-2 py-0.5 rounded font-bold ${
                s.sweepTimerMode === "danger" ? "bg-amber-500/25 text-amber-200 border border-amber-400/40" : "text-[#64789c]"
              }`}
              title="Early 25th-Percentile Danger Window Countdown (Earlier Warning)"
            >
              Early Danger (P25)
            </button>
          </div>

          {notifPerm === "default" && (
            <button
              onClick={() => void requestOsNotifications()}
              className="px-1.5 py-0.5 rounded bg-sky-500/15 hover:bg-sky-500/25 text-sky-300 border border-sky-400/30 font-semibold"
            >
              + OS Popups
            </button>
          )}
          {notifPerm === "granted" && (
            <span className="text-[#00e5a8] font-mono text-[9px]">OS Alerts Ready</span>
          )}
        </div>
      </div>

      {/* Scrollable Body: Active Symbol Heatmap Zones + Multi-Asset Radar */}
      <div className="flex-1 min-h-0 overflow-y-auto px-2.5 py-2 space-y-3">
        {/* Dual-Wall First-Passage Winner Bar */}
        {race && (
          <div className="p-2 rounded-xl bg-[#0f172a]/90 border border-sky-400/[0.16] space-y-1">
            <div className="flex items-center justify-between text-[9.5px] font-bold">
              <span className="text-[#00e5a8]">
                SHORT ABOVE 1ST {Math.round(race.forensic_short_first_prob * 100)}%
              </span>
              <span className="text-[#64789c] font-mono text-[8.5px]">FIRST-SWEEP RACE</span>
              <span className="text-[#ff8aa6]">
                LONG BELOW 1ST {Math.round(race.forensic_long_first_prob * 100)}%
              </span>
            </div>
            <div className="w-full h-2 rounded-full bg-[#ff3b6b]/35 overflow-hidden flex">
              <div
                className="h-full bg-gradient-to-r from-[#00e5a8] to-cyan-300 transition-all duration-500"
                style={{ width: `${Math.round(race.forensic_short_first_prob * 100)}%` }}
              />
            </div>
            <div className="flex items-center justify-between text-[9px] font-mono text-[#9db0d1]">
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
                  className={`p-2 rounded-xl border cursor-pointer transition-all hover:brightness-110 space-y-1.5 ${
                    remSec <= 1800
                      ? "bg-amber-500/[0.08] border-amber-400/45 shadow-[0_0_14px_rgba(245,158,11,0.14)]"
                      : isShort
                        ? "bg-[#00e5a8]/[0.05] border-[#00e5a8]/30"
                        : "bg-[#ff3b6b]/[0.05] border-[#ff3b6b]/30"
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
      </div>
    </div>
  );
});
