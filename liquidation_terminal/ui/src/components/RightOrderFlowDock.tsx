import React, { useMemo, useState } from "react";
import {
  Activity,
  BookOpen,
  Flame,
  Snowflake,
  Volume2,
  VolumeX,
  Waves,
  X,
} from "lucide-react";
import { ChartController } from "../charts/LegendChartEngine";
import { playBigLiqChime } from "../services/audioAlerts";
import { loadDeepTrades, loadLiqTape } from "../services/wsManager";
import { useTerminalStore, VenueFilter } from "../store/terminalStore";
import { fmtPx, fmtQtyCompact, fmtUsd } from "../utils/formatters";

interface Props {
  chartCtrl: React.MutableRefObject<ChartController | null>;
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
    default: return "text-slate-300 bg-white/5 border-white/10";
  }
}

function venueShort(v: string): string {
  switch (v.toLowerCase()) {
    case "binance": return "BN";
    case "bybit": return "BYB";
    case "gate": return "GATE";
    case "okx": return "OKX";
    default: return v.toUpperCase().slice(0, 4);
  }
}

export const RightOrderFlowDock: React.FC<Props> = ({ chartCtrl }) => {
  const s = useTerminalStore();
  const [domDepthMode, setDomDepthMode] = useState<"usd" | "venues">("usd");

  // Filtered liquidations
  const filteredLiqs = useMemo(() => {
    return s.liqTapeRows.filter((e) => {
      if (s.liqTapeScope === "sym" && e.sym !== s.sym) return false;
      if (s.liqTapeVenue !== "all" && e.venue !== s.liqTapeVenue) return false;
      return true;
    });
  }, [s.liqTapeRows, s.liqTapeScope, s.liqTapeVenue, s.sym]);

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

  // Filtered Deep Trades
  const filteredDeep = useMemo(() => {
    return s.deepTrades.filter((d) => {
      if (s.deepVenue !== "all" && d.venue !== s.deepVenue) return false;
      if (d.usd < s.deepThreshUsd) return false;
      return true;
    });
  }, [s.deepTrades, s.deepVenue, s.deepThreshUsd]);

  const ladderRows = s.ladderView.rows.slice(0, 14);
  const ladderMaxTot = useMemo(
    () => ladderRows.reduce((m, r) => Math.max(m, r.total), 1),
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
    <aside className="w-[332px] lg:w-[356px] shrink-0 flex flex-col bg-[#0a101d] border-l border-sky-400/[0.14] overflow-hidden select-none">
      {/* Top: Footprint Bid x Ask Ladder */}
      {s.showFpDrawer && (
        <div className="flex flex-col border-b border-sky-400/[0.14] max-h-[235px] shrink-0">
          <div className="flex items-center justify-between px-2.5 py-1.5 bg-[#0f172a]/90 border-b border-sky-400/[0.10]">
            <div className="min-w-0">
              <div className="flex items-center gap-1.5">
                <span className="text-[11px] font-bold text-[#eef4ff] tracking-tight">Footprint Bid x Ask Ladder</span>
                <span className={`px-1.5 py-[1px] rounded text-[9px] font-bold ${
                  s.ladderView.modeLbl === "LIVE BAR"
                    ? "bg-[#00e5a8]/15 text-[#00e5a8] border border-[#00e5a8]/30"
                    : "bg-sky-400/15 text-sky-300 border border-sky-400/30"
                }`}>
                  {s.ladderView.modeLbl}
                </span>
              </div>
              <div className="text-[10px] text-[#64789c] truncate">{s.ladderView.subtitle}</div>
            </div>
            <div className="flex items-center gap-2 shrink-0">
              <span className={`font-mono text-[10.5px] font-bold ${s.liveDelta >= 0 ? "text-[#00e5a8]" : "text-[#ff3b6b]"}`}>
                Δ {s.liveDelta >= 0 ? "+" : ""}{fmtQtyCompact(s.liveDelta)}
              </span>
              <button
                onClick={() => s.toggleFlag("showFpDrawer")}
                className="text-[#64789c] hover:text-[#eef4ff] p-0.5 rounded"
                title="Hide Footprint Ladder"
              >
                <X className="w-3.5 h-3.5" />
              </button>
            </div>
          </div>

          {s.ladderView.finNote && (
            <div className="px-2.5 py-1 text-[10px] font-semibold bg-amber-400/10 text-amber-300 border-b border-amber-400/20">
              {s.ladderView.finNote}
            </div>
          )}

          <div className="overflow-y-auto px-2 py-1 space-y-0.5 text-[10.5px] font-mono">
            {ladderRows.length === 0 ? (
              <div className="py-4 text-center text-[11px] text-[#64789c] font-sans">
                Click any candle or switch Footprint to inspect bid x ask rows.
              </div>
            ) : (
              ladderRows.map((row) => {
                const bidPct = Math.round((row.bid / ladderMaxTot) * 100);
                const askPct = Math.round((row.ask / ladderMaxTot) * 100);
                const isPoc = row.total === ladderMaxTot;
                return (
                  <div
                    key={row.price}
                    className={`grid grid-cols-[1fr_76px_1fr] items-center gap-1 px-1 py-[1.5px] rounded ${
                      isPoc ? "bg-amber-400/10 ring-1 ring-amber-400/35" : "hover:bg-white/[0.03]"
                    }`}
                  >
                    <div className="relative flex justify-end items-center pr-1 h-[16px] overflow-hidden rounded-sm">
                      <div
                        className="absolute right-0 top-0 bottom-0 bg-[#ff3b6b]/25"
                        style={{ width: `${bidPct}%` }}
                      />
                      <span className={`relative z-10 ${row.bid === 0 ? "text-amber-300 font-bold" : "text-[#fca5a5]"}`}>
                        {row.bid === 0 ? "0" : fmtQtyCompact(row.bid)}
                      </span>
                    </div>
                    <div className={`text-center font-bold ${isPoc ? "text-amber-300" : "text-[#eef4ff]"}`}>
                      {fmtPx(row.price)}
                    </div>
                    <div className="relative flex justify-start items-center pl-1 h-[16px] overflow-hidden rounded-sm">
                      <div
                        className="absolute left-0 top-0 bottom-0 bg-[#00e5a8]/25"
                        style={{ width: `${askPct}%` }}
                      />
                      <span className={`relative z-10 ${row.ask === 0 ? "text-amber-300 font-bold" : "text-[#6ee7b7]"}`}>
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

      {/* Side Dock 4-Tab Bar */}
      <div className="grid grid-cols-4 gap-1 p-1.5 bg-[#0a101d] border-b border-sky-400/[0.14] shrink-0">
        <button
          id="sideTabLiqBtn"
          onClick={() => s.setSideTab("liq")}
          className={`flex items-center justify-center gap-1 py-1.5 px-1 rounded-lg text-[10.5px] font-semibold transition border ${
            s.sideTab === "liq"
              ? "bg-[#ff3b6b]/15 text-[#ff8aa6] border-[#ff3b6b]/40 shadow-[0_0_10px_rgba(255,59,107,0.16)]"
              : "bg-white/[0.03] text-[#9db0d1] border-transparent hover:bg-white/[0.06]"
          }`}
        >
          <Flame className="w-3 h-3 shrink-0" />
          <span>Liqs</span>
          <span className="font-mono text-[9.5px] opacity-80">{filteredLiqs.length}</span>
        </button>

        <button
          id="sideTabIceBtn"
          onClick={() => s.setSideTab("ice")}
          className={`flex items-center justify-center gap-1 py-1.5 px-1 rounded-lg text-[10.5px] font-semibold transition border ${
            s.sideTab === "ice"
              ? "bg-cyan-400/15 text-cyan-200 border-cyan-400/45 shadow-[0_0_10px_rgba(34,211,238,0.18)]"
              : "bg-white/[0.03] text-[#9db0d1] border-transparent hover:bg-white/[0.06]"
          }`}
        >
          <Snowflake className="w-3 h-3 shrink-0" />
          <span>Ice</span>
          <span className="font-mono text-[9.5px] opacity-80">{filteredIce.length}</span>
        </button>

        <button
          id="sideTabDomBtn"
          onClick={() => s.setSideTab("dom")}
          className={`flex items-center justify-center gap-1 py-1.5 px-1 rounded-lg text-[10.5px] font-semibold transition border ${
            s.sideTab === "dom"
              ? "bg-sky-500/20 text-sky-200 border-sky-400/45 shadow-[0_0_10px_rgba(56,189,248,0.16)]"
              : "bg-white/[0.03] text-[#9db0d1] border-transparent hover:bg-white/[0.06]"
          }`}
        >
          <BookOpen className="w-3 h-3 shrink-0" />
          <span>DOM</span>
          <span className="font-mono text-[9px] opacity-80">{dom ? `${dom.spreadBps.toFixed(1)}b` : "--"}</span>
        </button>

        <button
          id="sideTabDeepBtn"
          onClick={() => s.setSideTab("deep")}
          className={`flex items-center justify-center gap-1 py-1.5 px-1 rounded-lg text-[10.5px] font-semibold transition border ${
            s.sideTab === "deep"
              ? "bg-amber-400/15 text-amber-200 border-amber-400/40"
              : "bg-white/[0.03] text-[#9db0d1] border-transparent hover:bg-white/[0.06]"
          }`}
        >
          <Waves className="w-3 h-3 shrink-0" />
          <span>Deep</span>
          <span className="font-mono text-[9.5px] opacity-80">{filteredDeep.length}</span>
        </button>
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
                  localStorage.setItem("bigLiqThreshUsd", String(v));
                  s.setFilterState({ bigLiqThreshUsd: v });
                }}
                className="h-6 px-1.5 rounded-md bg-[#060913]/90 border border-sky-400/[0.18] text-[10px] font-mono text-[#eef4ff]"
              >
                <option value={10000}>&gt;= $10K</option>
                <option value={50000}>&gt;= $50K</option>
                <option value={100000}>&gt;= $100K</option>
                <option value={250000}>&gt;= $250K</option>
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
            <div className="py-8 text-center text-[#64789c] font-sans text-[11px]">
              Listening to Binance · OKX · Bybit · Gate live forceOrder streams...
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
                    <span className="text-[#9db0d1]">@{fmtPx(ev.price)}</span>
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
                  localStorage.setItem("iceThreshUsd", String(v));
                  s.setFilterState({ iceThreshUsd: v });
                }}
                className="h-6 px-1.5 rounded-md bg-[#060913]/90 border border-sky-400/[0.18] text-[10px] font-mono text-[#eef4ff]"
              >
                <option value={5000}>&gt;= $5K</option>
                <option value={10000}>&gt;= $10K</option>
                <option value={25000}>&gt;= $25K</option>
                <option value={50000}>&gt;= $50K</option>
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
            <div className="py-8 text-center text-[#64789c] font-sans text-[11px]">
              Scanning Binance, OKX, Bybit & Gate order-book reloads and uniform sub-clips for hidden Icebergs...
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
                    <span className="text-[12px] font-bold text-[#eef4ff]">@{fmtPx(ev.price)}</span>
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

      {/* PANEL 3: VOLBOOK DEEPDOM (MULTI-EXCHANGE MERGED L2 DEPTH) */}
      <div id="liveDomSection" className={`${s.sideTab === "dom" ? "flex" : "hidden"} flex-col flex-1 min-h-0`}>
        <div className="px-2.5 py-2 border-b border-sky-400/[0.10] bg-[#0c1424]/70 shrink-0 space-y-1.5">
          <div className="flex items-center justify-between">
            <div>
              <div className="text-[11px] font-bold text-[#eef4ff]">VolBook Consolidated DOM</div>
              <div className="text-[9.5px] text-[#64789c]">Binance + OKX + Bybit + Gate L2 Depth</div>
            </div>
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
          </div>

          {dom && (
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
        </div>

        <div className="flex-1 overflow-y-auto p-1.5 font-mono text-[10px] space-y-0.5">
          {!dom ? (
            <div className="py-8 text-center text-[#64789c] font-sans text-[11px]">Loading L2 consolidated DOM...</div>
          ) : (
            <>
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
                  <span className="relative z-10 font-bold text-[#ff8aa6]">{fmtPx(lvl.price)}</span>
                  {domDepthMode === "usd" ? (
                    <div className="relative z-10 flex items-center gap-2">
                      <span className="text-[#eef4ff] font-bold">{fmtUsd(lvl.totalUsd)}</span>
                      <span className="text-[#64789c] w-12 text-right">{fmtUsd(lvl.cumUsd)}</span>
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
                <span className="font-bold text-[#eef4ff]">MID ${fmtPx(dom.midPrice)}</span>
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
                  <span className="relative z-10 font-bold text-[#00e5a8]">{fmtPx(lvl.price)}</span>
                  {domDepthMode === "usd" ? (
                    <div className="relative z-10 flex items-center gap-2">
                      <span className="text-[#eef4ff] font-bold">{fmtUsd(lvl.totalUsd)}</span>
                      <span className="text-[#64789c] w-12 text-right">{fmtUsd(lvl.cumUsd)}</span>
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

      {/* PANEL 4: DEEP TRADES (STATISTICAL WHALE & ABSORPTION PRINTS) */}
      <div id="liveDeepSection" className={`${s.sideTab === "deep" ? "flex" : "hidden"} flex-col flex-1 min-h-0`}>
        <div className="px-2.5 py-2 border-b border-sky-400/[0.10] space-y-1.5 bg-[#0c1424]/70 shrink-0">
          <div className="flex items-center justify-between">
            <span className="text-[11px] font-bold text-[#eef4ff]">Institutional Deep Trades</span>
            <select
              id="deepThreshSel"
              value={s.deepThreshUsd}
              onChange={(e) => {
                const val = Number(e.target.value);
                try { localStorage.setItem("deepThreshUsd", String(val)); } catch {}
                s.setFilterState({ deepThreshUsd: val });
                void loadDeepTrades();
              }}
              className="h-6 px-1.5 rounded-md bg-[#060913]/90 border border-[#512FEB]/40 text-[10px] font-mono text-[#eef4ff]"
            >
              <option value={15000}>&gt;= $15K</option>
              <option value={25000}>&gt;= $25K</option>
              <option value={50000}>&gt;= $50K</option>
              <option value={100000}>&gt;= $100K</option>
              <option value={250000}>&gt;= $250K</option>
              <option value={500000}>&gt;= $500K</option>
            </select>
          </div>

          <div className="grid grid-cols-5 gap-1">
            {VENUES.map((v) => (
              <button
                key={v.key}
                onClick={() => s.setFilterState({ deepVenue: v.key })}
                className={`py-1 rounded text-[9.5px] font-bold border transition ${
                  s.deepVenue === v.key
                    ? "bg-amber-400/20 text-amber-200 border-amber-400/45"
                    : "bg-[#060913]/70 text-[#64789c] border-sky-400/[0.10] hover:text-[#eef4ff]"
                }`}
              >
                {v.label}
              </button>
            ))}
          </div>
        </div>

        <div className="flex-1 overflow-y-auto p-1.5 space-y-1 font-mono text-[10.5px]">
          {filteredDeep.length === 0 ? (
            <div className="py-8 text-center text-[#64789c] font-sans text-[11px]">
              Waiting for institutional aggressive prints &gt;= {fmtUsd(s.deepThreshUsd)}...
            </div>
          ) : (
            filteredDeep.slice(0, 100).map((d) => {
              const tStr = new Date(d.t).toISOString().slice(11, 19);
              const isBuy = d.side === "buy";
              return (
                <div
                  key={d.id}
                  onClick={() => {
                    s.pinLevel(`deep:${d.id}`, d.price, isBuy ? "long" : "short", `DEEP ${d.tag}`, d.usd, ["FLOW"]);
                    chartCtrl.current?.redraw();
                  }}
                  className="flex items-center justify-between gap-1 px-2 py-1.5 rounded-lg bg-[#0f172a]/70 border border-sky-400/[0.10] hover:border-amber-400/40 cursor-pointer"
                >
                  <div className="flex items-center gap-1.5 min-w-0">
                    <span className="text-[#64789c] text-[9.5px]">{tStr}</span>
                    <span className={`px-1 py-[1px] rounded text-[9px] font-bold ${
                      isBuy ? "bg-[#00f5d4]/15 text-[#00f5d4]" : "bg-[#f038ff]/15 text-[#f038ff]"
                    }`}>
                      {isBuy ? "BUY" : "SELL"}
                    </span>
                    <span className={`px-1 py-[1px] rounded text-[8.5px] font-bold ${
                      d.tag === "ABSORBED"
                        ? "bg-amber-400/15 text-amber-300 border border-amber-400/35"
                        : d.instTier === "MEGA"
                        ? "bg-[#512FEB]/30 text-violet-200 border border-[#512FEB]/55"
                        : "bg-sky-400/15 text-sky-300 border border-sky-400/30"
                    }`}>
                      {d.instTier === "MEGA" ? `MEGA·${d.tag}` : d.tag}
                    </span>
                    {Number(d.zScore ?? 0) > 0 && (
                      <span className="text-[8.5px] font-mono text-cyan-200/80">
                        Z{Number(d.zScore).toFixed(1)}{(d.ticksCount ?? 1) > 1 ? `·${d.ticksCount}t` : ""}
                      </span>
                    )}
                  </div>

                  <div className="flex items-center gap-1.5 shrink-0">
                    <span className="text-[#9db0d1]">@{fmtPx(d.price)}</span>
                    <span className={`font-bold ${isBuy ? "text-[#00f5d4]" : "text-[#f038ff]"}`}>
                      {fmtUsd(d.usd)}
                    </span>
                    <span className={`px-1 py-[1px] rounded text-[8.5px] font-bold border ${venueBadgeClass(d.venue)}`}>
                      {venueShort(d.venue)}
                    </span>
                  </div>
                </div>
              );
            })
          )}
        </div>
      </div>

      {/* Quick Footer Telemetry Strip */}
      <div className="px-2.5 py-1.5 border-t border-sky-400/[0.12] bg-[#060913]/85 flex items-center justify-between text-[10px] font-mono text-[#64789c] shrink-0">
        <span className="inline-flex items-center gap-1">
          <Activity className="w-3 h-3 text-[#00e5a8]" />
          <span>4-Venue Sync</span>
        </span>
        {s.gexData?.available ? (
          <span className={s.gexData.regime?.startsWith("POSITIVE") ? "text-[#00e5a8]" : "text-[#ff8aa6]"}>
            GEX {s.gexData.regime?.startsWith("POSITIVE") ? "+PIN" : "-VOL"} Flip ${fmtPx(s.gexData.gammaFlipPrice || 0)}
          </span>
        ) : (
          <span>Zero Mock Telemetry</span>
        )}
      </div>
    </aside>
  );
};
