import React, { useMemo, useState } from "react";
import { Layers, RefreshCw, ShieldAlert, Zap } from "lucide-react";
import { useShallow } from "zustand/react/shallow";
import { ChartController } from "../charts/LegendChartEngine";
import { loadLadders } from "../services/wsManager";
import { useTerminalStore } from "../store/terminalStore";
import { LadderGranularity, LadderLevelRow, isFxSym } from "../types/terminal";
import { fmtPx, fmtUsd, makeLevelKey } from "../utils/formatters";

interface Props {
  chartCtrl: React.MutableRefObject<ChartController | null>;
}

const GRAN_OPTIONS: { id: LadderGranularity; label: string }[] = [
  { id: "fine", label: "Fine" },
  { id: "medium", label: "Medium" },
  { id: "coarse", label: "Coarse" },
];

export const StopsLaddersPanel = React.memo(function StopsLaddersPanel({ chartCtrl }: Props) {
  const s = useTerminalStore(
    useShallow((st) => ({
      sym: st.sym,
      laddersData: st.laddersData,
      laddersLoading: st.laddersLoading,
      laddersView: st.laddersView,
      laddersGranularity: st.laddersGranularity,
      livePrice: st.livePrice,
      data: st.data,
      highlightedLevels: st.highlightedLevels,
      setFilterState: st.setFilterState,
      pinLevel: st.pinLevel,
    })),
  );

  const [hoverIdx, setHoverIdx] = useState<number | null>(null);
  const fx = isFxSym(s.sym);
  const pxPre = fx ? "" : "$";

  const payload = s.laddersData;
  const activeBook = s.laddersView === "stops" ? payload?.stops : payload?.liquidations;
  const mark = Number(s.livePrice || payload?.mark || s.data?.lastPrice || 0);

  // Focus chart levels near spot (±20%) when in Fine view so dense bars remain crisp, or all quantized bands
  const visibleLevels: LadderLevelRow[] = useMemo(() => {
    const raw = activeBook?.levels || [];
    if (!raw.length || !(mark > 0)) return raw;
    if (raw.length <= 42) return raw;
    const band = s.laddersGranularity === "fine" ? 0.14 : 0.25;
    const filtered = raw.filter((r) => Math.abs(r.price - mark) / mark <= band);
    return filtered.length >= 8 ? filtered : raw.slice(0, 60);
  }, [activeBook?.levels, mark, s.laddersGranularity]);

  const spotIdx = useMemo(() => {
    if (!visibleLevels.length || !(mark > 0)) return 0;
    let best = 0;
    let bestDiff = Infinity;
    for (let i = 0; i < visibleLevels.length; i++) {
      const d = Math.abs(visibleLevels[i].price - mark);
      if (d < bestDiff) {
        bestDiff = d;
        best = i;
      }
    }
    return best;
  }, [visibleLevels, mark]);

  const chartStats = useMemo(() => {
    let maxBar = 1;
    let maxCum = 1;
    for (const r of visibleLevels) {
      maxBar = Math.max(maxBar, r.belowUsd, r.aboveUsd);
      maxCum = Math.max(maxCum, r.cumBelowUsd, r.cumAboveUsd);
    }
    return { maxBar, maxCum };
  }, [visibleLevels]);

  const pinLevelBand = (price: number, side: "long" | "short", usd: number, label: string) => {
    const key = makeLevelKey(s.sym, side, price);
    s.pinLevel(
      key,
      price,
      side,
      `${label} @ ${pxPre}${fmtPx(price)} (${fmtUsd(usd)})`,
      usd,
      [s.laddersView.toUpperCase()],
    );
    chartCtrl.current?.redraw();
  };

  const isStops = s.laddersView === "stops";
  const aboveColor = isStops ? "#3b82f6" : "#00e5a8";
  const belowColor = isStops ? "#eab308" : "#ff3b6b";
  const aboveLabel = isStops ? "Buy stops" : "Short liquidations";
  const belowLabel = isStops ? "Sell stops" : "Long liquidations";
  const cumAboveLabel = isStops ? "Cumulative buys" : "Cumulative shorts";
  const cumBelowLabel = isStops ? "Cumulative sells" : "Cumulative longs";

  const svgW = 360;
  const svgH = 148;
  const padL = 8;
  const padR = 8;
  const padT = 12;
  const padB = 20;
  const plotW = svgW - padL - padR;
  const plotH = svgH - padT - padB;
  const baseY = padT + plotH;

  const hoverRow = hoverIdx !== null && hoverIdx >= 0 && hoverIdx < visibleLevels.length ? visibleLevels[hoverIdx] : null;

  const cumBelowPath = useMemo(() => {
    if (visibleLevels.length < 2) return "";
    const pts: string[] = [];
    for (let i = 0; i <= spotIdx; i++) {
      const x = padL + ((i + 0.5) / visibleLevels.length) * plotW;
      const y = baseY - (visibleLevels[i].cumBelowUsd / chartStats.maxCum) * plotH;
      pts.push(`${x.toFixed(1)},${y.toFixed(1)}`);
    }
    return pts.join(" ");
  }, [visibleLevels, spotIdx, chartStats.maxCum, plotW, plotH, baseY]);

  const cumAbovePath = useMemo(() => {
    if (visibleLevels.length < 2) return "";
    const pts: string[] = [];
    for (let i = spotIdx; i < visibleLevels.length; i++) {
      const x = padL + ((i + 0.5) / visibleLevels.length) * plotW;
      const y = baseY - (visibleLevels[i].cumAboveUsd / chartStats.maxCum) * plotH;
      pts.push(`${x.toFixed(1)},${y.toFixed(1)}`);
    }
    return pts.join(" ");
  }, [visibleLevels, spotIdx, chartStats.maxCum, plotW, plotH, baseY]);

  const dominoAll = payload?.dominoes?.all || [];
  const hlStops = payload?.hlWhaleStops || [];
  const hlLiqs = payload?.hlWhaleLiqs || [];

  return (
    <div className="flex-1 min-h-0 flex flex-col bg-[#060913]/80 text-[#eef4ff] font-mono">
      {/* Top Toolbar mirroring Hyperdash Stops / Liquidations controls */}
      <div className="px-2.5 py-1.5 border-b border-white/[0.07] flex items-center justify-between gap-1.5 flex-wrap bg-[#090d16]">
        <div className="inline-flex rounded border border-white/10 overflow-hidden bg-black/30">
          <button
            id="ladderModeLiqsBtn"
            type="button"
            onClick={() => s.setFilterState({ laddersView: "liquidations" })}
            className={`px-2 py-0.5 text-[10px] font-bold transition ${
              !isStops ? "bg-white/15 text-white" : "text-[#8b94a8] hover:text-white"
            }`}
          >
            Liquidations
          </button>
          <button
            id="ladderModeStopsBtn"
            type="button"
            onClick={() => s.setFilterState({ laddersView: "stops" })}
            className={`px-2 py-0.5 text-[10px] font-bold transition ${
              isStops ? "bg-white/15 text-white" : "text-[#8b94a8] hover:text-white"
            }`}
          >
            Stops
          </button>
        </div>

        <div className="inline-flex items-center gap-1">
          <div className="inline-flex rounded border border-white/10 overflow-hidden bg-black/30">
            {GRAN_OPTIONS.map((g) => (
              <button
                key={g.id}
                type="button"
                onClick={() => {
                  s.setFilterState({ laddersGranularity: g.id });
                  window.setTimeout(() => void loadLadders(), 10);
                }}
                className={`px-1.5 py-0.5 text-[9.5px] font-semibold transition ${
                  s.laddersGranularity === g.id ? "bg-sky-500/25 text-sky-200" : "text-[#64789c] hover:text-white"
                }`}
              >
                {g.label}
              </button>
            ))}
          </div>

          {payload?.maxLeverage ? (
            <span
              className="px-1.5 py-0.5 rounded bg-sky-500/15 border border-sky-400/25 text-sky-200 text-[9px] font-bold"
              title="Asset-aware maximum leverage cap enforced on liquidation tiers"
            >
              {Math.round(payload.maxLeverage)}× Max
            </span>
          ) : null}

          <button
            type="button"
            onClick={() => void loadLadders()}
            className="p-1 rounded border border-white/10 hover:bg-white/10 text-[#9db0d1]"
            title="Refresh Liquidations & Stops Ladders"
          >
            <RefreshCw className={`w-3 h-3 ${s.laddersLoading ? "animate-spin" : ""}`} />
          </button>
        </div>
      </div>

      {/* Legend & Cumulative Totals Strip */}
      <div className="px-2.5 py-1 border-b border-white/[0.06] flex items-center justify-between gap-2 text-[9.5px] bg-[#070b14]">
        <div className="flex items-center gap-2.5 truncate">
          <span className="inline-flex items-center gap-1">
            <i className="w-2 h-2 rounded-xs inline-block" style={{ backgroundColor: belowColor }} />
            <span className="text-[#9db0d1]">{belowLabel}:</span>
            <b style={{ color: belowColor }}>{fmtUsd(activeBook?.totalBelowUsd || 0)}</b>
          </span>
          <span className="inline-flex items-center gap-1">
            <i className="w-2 h-2 rounded-xs inline-block" style={{ backgroundColor: aboveColor }} />
            <span className="text-[#9db0d1]">{aboveLabel}:</span>
            <b style={{ color: aboveColor }}>{fmtUsd(activeBook?.totalAboveUsd || 0)}</b>
          </span>
        </div>
        {mark > 0 && (
          <span className="text-[9px] px-1.5 py-0.5 rounded bg-emerald-500/15 text-emerald-300 border border-emerald-400/25 shrink-0">
            {pxPre}{fmtPx(mark)}
          </span>
        )}
      </div>

      {/* Scrollable Body */}
      <div className="flex-1 min-h-0 overflow-y-auto p-2 space-y-2.5">
        {/* SVG Dual-Axis Histogram + Outward Cumulative Curves */}
        <div className="rounded-lg border border-white/[0.08] bg-[#090e1a] p-2 relative">
          {visibleLevels.length === 0 ? (
            <div className="h-[148px] flex flex-col items-center justify-center text-[10.5px] text-[#64789c] gap-1">
              <Layers className="w-4 h-4 opacity-70" />
              <span>{s.laddersLoading ? `Building ${s.sym} ${s.laddersView} ladder...` : `No ${s.laddersView} bands computed yet.`}</span>
            </div>
          ) : (
            <>
              <svg
                viewBox={`0 0 ${svgW} ${svgH}`}
                className="w-full h-[148px] select-none overflow-visible"
                onMouseLeave={() => setHoverIdx(null)}
              >
                {/* Cumulative shaded areas & lines */}
                {cumBelowPath && (
                  <polyline
                    fill="none"
                    stroke={belowColor}
                    strokeOpacity={0.75}
                    strokeWidth={1.35}
                    points={cumBelowPath}
                  />
                )}
                {cumAbovePath && (
                  <polyline
                    fill="none"
                    stroke={aboveColor}
                    strokeOpacity={0.75}
                    strokeWidth={1.35}
                    points={cumAbovePath}
                  />
                )}

                {/* Vertical bars per price bucket */}
                {visibleLevels.map((row, idx) => {
                  const slotW = plotW / visibleLevels.length;
                  const barW = Math.max(1.5, slotW * 0.72);
                  const x = padL + idx * slotW + (slotW - barW) * 0.5;
                  const hBelow = (row.belowUsd / chartStats.maxBar) * plotH;
                  const hAbove = (row.aboveUsd / chartStats.maxBar) * plotH;
                  const isHover = hoverIdx === idx;
                  return (
                    <g
                      key={`${row.minPrice}:${idx}`}
                      className="cursor-pointer"
                      onMouseEnter={() => setHoverIdx(idx)}
                      onClick={() => {
                        const domSide = row.aboveUsd >= row.belowUsd ? "short" : "long";
                        const val = Math.max(row.aboveUsd, row.belowUsd);
                        pinLevelBand(row.price, domSide, val, isStops ? (domSide === "short" ? "Buy Stop" : "Sell Stop") : (domSide === "short" ? "Short Liq" : "Long Liq"));
                      }}
                    >
                      <rect x={padL + idx * slotW} y={padT} width={slotW} height={plotH} fill={isHover ? "rgba(255,255,255,0.06)" : "transparent"} />
                      {hBelow > 0.4 && (
                        <rect x={x} y={baseY - hBelow} width={barW} height={hBelow} fill={belowColor} fillOpacity={isHover ? 1 : 0.85} rx={0.6} />
                      )}
                      {hAbove > 0.4 && (
                        <rect x={x} y={baseY - hAbove} width={barW} height={hAbove} fill={aboveColor} fillOpacity={isHover ? 1 : 0.85} rx={0.6} />
                      )}
                    </g>
                  );
                })}

                {/* Spot dashed divider line */}
                {visibleLevels.length > 0 && (
                  <line
                    x1={padL + ((spotIdx + 0.5) / visibleLevels.length) * plotW}
                    y1={padT}
                    x2={padL + ((spotIdx + 0.5) / visibleLevels.length) * plotW}
                    y2={baseY}
                    stroke="#00e5a8"
                    strokeDasharray="3 2"
                    strokeWidth={1}
                  />
                )}

                {/* X-axis price ticks */}
                <text x={padL} y={svgH - 4} fill="#64789c" fontSize="8.5" textAnchor="start">
                  {pxPre}{fmtPx(visibleLevels[0].price)}
                </text>
                <text x={padL + ((spotIdx + 0.5) / visibleLevels.length) * plotW} y={svgH - 4} fill="#00e5a8" fontSize="8.5" textAnchor="middle" fontWeight="bold">
                  {pxPre}{fmtPx(mark)}
                </text>
                <text x={svgW - padR} y={svgH - 4} fill="#64789c" fontSize="8.5" textAnchor="end">
                  {pxPre}{fmtPx(visibleLevels[visibleLevels.length - 1].price)}
                </text>
              </svg>

              {/* Interactive Bucket Hover Readout */}
              <div className="mt-1 pt-1 border-t border-white/[0.06] flex items-center justify-between gap-2 text-[9.5px] min-h-[20px]">
                {hoverRow ? (
                  <>
                    <span className="text-[#eef4ff] font-bold">
                      {pxPre}{fmtPx(hoverRow.price)} <small className="text-[#64789c]">({hoverRow.distPct >= 0 ? "+" : ""}{hoverRow.distPct.toFixed(1)}%)</small>
                    </span>
                    <span className="truncate">
                      {hoverRow.aboveUsd > 0 && (
                        <span style={{ color: aboveColor }} className="mr-2">
                          {aboveLabel}: <b>{fmtUsd(hoverRow.aboveUsd)}</b> · Cum <b>{fmtUsd(hoverRow.cumAboveUsd)}</b>
                        </span>
                      )}
                      {hoverRow.belowUsd > 0 && (
                        <span style={{ color: belowColor }}>
                          {belowLabel}: <b>{fmtUsd(hoverRow.belowUsd)}</b> · Cum <b>{fmtUsd(hoverRow.cumBelowUsd)}</b>
                        </span>
                      )}
                    </span>
                  </>
                ) : (
                  <span className="text-[#64789c]">
                    Hover bars for {cumAboveLabel} / {cumBelowLabel} · Click to pin level
                  </span>
                )}
              </div>
            </>
          )}
        </div>

        {/* STOP-TO-LIQUIDATION DOMINO PAIRS */}
        <div className="space-y-1">
          <div className="flex items-center justify-between text-[10px] font-bold uppercase tracking-wider text-[#9db0d1]">
            <span className="inline-flex items-center gap-1">
              <Zap className="w-3 h-3 text-amber-300" />
              <span>Stop → Liquidation Dominoes ({dominoAll.length})</span>
            </span>
            <span className="text-[9px] font-normal text-[#64789c]">Ignition → Cascade</span>
          </div>

          {dominoAll.length === 0 ? (
            <div className="rounded border border-white/[0.06] bg-[#090e1a] px-2.5 py-2 text-[10px] text-[#64789c]">
              No paired Stop-to-Liquidation dominoes within ±3.5% cluster spacing right now.
            </div>
          ) : (
            dominoAll.slice(0, 6).map((dm, idx) => {
              const up = dm.direction === "above";
              const key = makeLevelKey(s.sym, up ? "short" : "long", dm.liqWallPx);
              const pinned = s.highlightedLevels.some((h) => h.key === key);
              return (
                <button
                  key={`${dm.kind}:${dm.ignitionStopPx}:${dm.liqWallPx}:${idx}`}
                  type="button"
                  onClick={() => pinLevelBand(dm.liqWallPx, up ? "short" : "long", dm.combinedUsd, up ? "Domino Short Liq" : "Domino Long Liq")}
                  className={`w-full text-left rounded-lg border px-2 py-1.5 transition space-y-0.5 ${
                    pinned ? "border-amber-400/50 bg-amber-500/10" : "border-white/[0.07] bg-[#090e1a] hover:bg-[#0f1729]"
                  }`}
                >
                  <div className="flex items-center justify-between text-[10px]">
                    <span className={`font-bold ${up ? "text-sky-300" : "text-amber-300"}`}>
                      {up ? "▲ BUY STOP → SHORT LIQ" : "▼ SELL STOP → LONG LIQ"}
                    </span>
                    <b className="text-[#eef4ff]">{fmtUsd(dm.combinedUsd)}</b>
                  </div>
                  <div className="flex items-center justify-between text-[9.5px] text-[#9db0d1]">
                    <span>
                      Ignite <b className="text-white">{pxPre}{fmtPx(dm.ignitionStopPx)}</b> ({fmtUsd(dm.ignitionStopUsd)}) → Wall{" "}
                      <b className={up ? "text-[#00e5a8]" : "text-[#ff8aa6]"}>{pxPre}{fmtPx(dm.liqWallPx)}</b> ({fmtUsd(dm.liqWallUsd)})
                    </span>
                    <span className="text-[#64789c]">gap {dm.gapPct.toFixed(1)}%</span>
                  </div>
                </button>
              );
            })
          )}
        </div>

        {/* LIVE HL WHALE RESTING TRIGGERS & LIQUIDATIONS */}
        {(hlStops.length > 0 || hlLiqs.length > 0) && (
          <div className="space-y-1">
            <div className="flex items-center justify-between text-[10px] font-bold uppercase tracking-wider text-[#9db0d1]">
              <span className="inline-flex items-center gap-1">
                <ShieldAlert className="w-3 h-3 text-cyan-300" />
                <span>HL Whale Triggers &amp; LiqPx ({hlStops.length + hlLiqs.length})</span>
              </span>
            </div>
            <div className="space-y-1">
              {hlStops.slice(0, 4).map((ws, i) => (
                <div
                  key={`hls:${i}:${ws.price}`}
                  className="flex items-center justify-between rounded border border-white/[0.06] bg-[#090e1a] px-2 py-1 text-[9.5px]"
                >
                  <span className="truncate text-[#9db0d1]">
                    <b className={ws.side === "buy" ? "text-sky-300" : "text-amber-300"}>{ws.side.toUpperCase()} STOP</b> · {ws.wallet}
                  </span>
                  <span className="shrink-0">
                    <b className="text-white">{pxPre}{fmtPx(ws.price)}</b> · {fmtUsd(ws.usd)}
                  </span>
                </div>
              ))}
              {hlLiqs.slice(0, 4).map((wl, i) => (
                <div
                  key={`hll:${i}:${wl.liqPx}`}
                  className="flex items-center justify-between rounded border border-white/[0.06] bg-[#090e1a] px-2 py-1 text-[9.5px]"
                >
                  <span className="truncate text-[#9db0d1]">
                    <b className={wl.side === "long" ? "text-[#ff8aa6]" : "text-[#00e5a8]"}>{wl.side.toUpperCase()} LIQ</b> · {wl.wallet}
                  </span>
                  <span className="shrink-0">
                    <b className="text-white">{pxPre}{fmtPx(wl.liqPx)}</b> · {fmtUsd(wl.usd)}
                  </span>
                </div>
              ))}
            </div>
          </div>
        )}
      </div>
    </div>
  );
});
