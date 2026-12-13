import React, { useMemo } from "react";
import { Layers, RefreshCw } from "lucide-react";
import { useShallow } from "zustand/react/shallow";
import { ChartController } from "../charts/LegendChartEngine";
import { loadWhaleBookmap } from "../services/wsManager";
import { useTerminalStore } from "../store/terminalStore";
import { BookmapWallRow } from "../types/terminal";
import { fmtPx, fmtUsd } from "../utils/formatters";

interface Props {
  chartCtrl: React.MutableRefObject<ChartController | null>;
  view: "cg_book" | "cg_history";
}

function fmtAgeCompact(sec: number): string {
  const s = Math.max(0, Math.round(sec));
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m ${s % 60}s`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
  return `${Math.floor(s / 86400)}d ${Math.floor((s % 86400) / 3600)}h`;
}

function exTag(ex: string): string {
  const k = ex.toLowerCase();
  if (k.startsWith("bin")) return "BN";
  if (k.startsWith("byb")) return "BYB";
  if (k.startsWith("bitg")) return "BG";
  if (k.startsWith("gate")) return "GT";
  if (k.startsWith("okx")) return "OKX";
  if (k.startsWith("ast")) return "AST";
  return ex.slice(0, 3).toUpperCase();
}

export const WhaleBookmapSection = React.memo(function WhaleBookmapSection({ chartCtrl, view }: Props) {
  const s = useTerminalStore(useShallow((st) => ({
    sym: st.sym,
    pxDec: st.data?.priceDecimals,
    pxStep: st.data?.priceStep,
    chartType: st.chartType,
    data: st.whaleBookmapData,
    loading: st.whaleBookmapLoading,
    minUsd: st.bookmapMinUsd,
    market: st.bookmapMarket,
    exchange: st.bookmapExchange,
    bandPct: st.bookmapBandPct,
    selectedId: st.selectedBookmapWallId,
    setFilterState: st.setFilterState,
    setChartType: st.setChartType,
    pinLevel: st.pinLevel,
  })));

  const d = s.data;
  const filteredOpen = useMemo(() => {
    const rows = d?.openWalls || [];
    return rows.filter((w) => {
      if ((w.remainingUsd || w.usd || 0) < s.minUsd) return false;
      if (s.market === "futures" && w.marketType !== "Perp") return false;
      if (s.market === "spot" && w.marketType !== "Spot") return false;
      if (s.exchange !== "all" && w.exchange.toLowerCase() !== s.exchange.toLowerCase()) return false;
      return true;
    });
  }, [d, s.minUsd, s.market, s.exchange]);

  const filteredHistory = useMemo(() => {
    const rows = d?.historyWalls || [];
    return rows.filter((w) => {
      if ((w.usd || w.initialUsd || 0) < s.minUsd) return false;
      if (s.market === "futures" && w.marketType !== "Perp") return false;
      if (s.market === "spot" && w.marketType !== "Spot") return false;
      if (s.exchange !== "all" && w.exchange.toLowerCase() !== s.exchange.toLowerCase()) return false;
      return true;
    });
  }, [d, s.minUsd, s.market, s.exchange]);

  const maxBarUsd = useMemo(() => {
    if (!filteredOpen.length) return 1;
    return Math.max(1, ...filteredOpen.map((w) => w.remainingUsd || w.usd || 0));
  }, [filteredOpen]);

  const { asks, bids } = useMemo(() => {
    const last = d?.lastPrice || 0;
    const askRows = filteredOpen
      .filter((w) => w.side === "ask" || (last > 0 && w.price > last))
      .sort((a, b) => b.price - a.price);
    const bidRows = filteredOpen
      .filter((w) => w.side === "bid" && !(last > 0 && w.price > last))
      .sort((a, b) => b.price - a.price);
    return { asks: askRows.slice(-60), bids: bidRows.slice(0, 60) };
  }, [d?.lastPrice, filteredOpen]);

  const handleSelectWall = (w: BookmapWallRow) => {
    s.setFilterState({ selectedBookmapWallId: w.id });
    s.pinLevel(
      `bm:${w.id}`,
      w.price,
      w.side === "bid" ? "long" : "short",
      `${exTag(w.exchange)} ${w.side.toUpperCase()} ${fmtUsd(w.usd)}`,
      w.usd,
      [w.marketType],
    );
    chartCtrl.current?.redraw();
  };

  if (!d && s.loading) {
    return (
      <div className="flex-1 flex items-center justify-center text-[11px] text-[#8b94a8] p-4">
        Loading CoinGlass multi-venue large orders & Bookmap bands for {s.sym}...
      </div>
    );
  }

  if (d && !d.supported) {
    return (
      <div className="flex-1 flex flex-col items-center justify-center text-center text-[11px] text-[#8b94a8] p-4 gap-2">
        <span>{d.reason || `${s.sym} is not covered by CoinGlass Large Orderbook.`}</span>
        <button
          onClick={() => void loadWhaleBookmap(true)}
          className="px-2.5 py-1 rounded bg-white/10 text-[#eef4ff] text-[10px] hover:bg-white/15"
        >
          Retry
        </button>
      </div>
    );
  }

  const imb = d?.imbalance;
  const bidPct = imb?.bidPct ?? 50;
  const askPct = imb?.askPct ?? 50;

  return (
    <div className="flex-1 flex flex-col min-h-0">
      {/* Controls & Filters */}
      <div className="px-2.5 py-1.5 border-b border-sky-400/[0.10] bg-[#0b1220]/70 space-y-1.5 shrink-0">
        <div className="flex items-center gap-1 flex-wrap text-[9.5px]">
          <select
            aria-label="Bookmap minimum order size"
            value={s.minUsd}
            onChange={(e) => {
              const val = Number(e.target.value);
              try { localStorage.setItem("bookmapMinUsd", String(val)); } catch {}
              s.setFilterState({ bookmapMinUsd: val });
              window.setTimeout(() => void loadWhaleBookmap(true), 10);
            }}
            className="h-6 px-1.5 rounded bg-[#060913]/90 border border-teal-400/35 font-mono text-[#eef4ff]"
          >
            {[25_000, 50_000, 100_000, 250_000, 500_000, 1_000_000, 2_000_000, 5_000_000].map((v) => (
              <option key={v} value={v}>&ge; {fmtUsd(v)}</option>
            ))}
          </select>

          <select
            aria-label="Bookmap market scope"
            value={s.market}
            onChange={(e) => {
              s.setFilterState({ bookmapMarket: e.target.value as "all" | "futures" | "spot" });
              window.setTimeout(() => void loadWhaleBookmap(true), 10);
            }}
            className="h-6 px-1.5 rounded bg-[#060913]/90 border border-sky-400/25 text-[#eef4ff]"
          >
            <option value="all">All Mkts</option>
            <option value="futures">Perp Only</option>
            <option value="spot">Spot Only</option>
          </select>

          <select
            aria-label="Bookmap venue filter"
            value={s.exchange}
            onChange={(e) => {
              s.setFilterState({ bookmapExchange: e.target.value });
              window.setTimeout(() => void loadWhaleBookmap(true), 10);
            }}
            className="h-6 px-1.5 rounded bg-[#060913]/90 border border-sky-400/25 text-[#eef4ff] max-w-[92px]"
          >
            <option value="all">All Venues</option>
            {(d?.supportedExchanges || []).map((ex) => (
              <option key={ex} value={ex}>{ex}</option>
            ))}
          </select>

          <button
            onClick={() => {
              s.setChartType(s.chartType === "bookmap" ? "candles" : "bookmap");
              if (s.chartType !== "bookmap") void loadWhaleBookmap();
            }}
            className={`ml-auto h-6 px-2 rounded border text-[9.5px] font-bold inline-flex items-center gap-1 transition ${
              s.chartType === "bookmap"
                ? "bg-teal-400/20 text-teal-200 border-teal-400/45"
                : "bg-[#060913]/80 text-[#9db0d1] border-sky-400/20 hover:text-white"
            }`}
            title="Switch main chart to Bookmap Liquidity Bands + Large Trade Bubbles"
          >
            <Layers className="w-3 h-3" />
            <span>{s.chartType === "bookmap" ? "Bookmap ON" : "Bookmap"}</span>
          </button>

          <button
            onClick={() => void loadWhaleBookmap(true)}
            title="Refresh CoinGlass Large Orderbook"
            className="h-6 w-6 rounded bg-[#060913]/80 border border-sky-400/20 flex items-center justify-center text-[#9db0d1] hover:text-white"
          >
            <RefreshCw className={`w-3 h-3 ${s.loading ? "animate-spin text-teal-300" : ""}`} />
          </button>
        </div>

        <div className="flex items-center gap-1 overflow-x-auto text-[8.5px] font-mono pt-0.5">
          {([100_000, 250_000, 500_000, 1_000_000, 2_000_000, 5_000_000] as const).map((preset) => (
            <button
              key={preset}
              type="button"
              onClick={() => {
                try { localStorage.setItem("bookmapMinUsd", String(preset)); } catch {}
                s.setFilterState({ bookmapMinUsd: preset });
                window.setTimeout(() => void loadWhaleBookmap(true), 10);
              }}
              className={`px-1.5 py-0.5 rounded border shrink-0 transition ${
                s.minUsd === preset
                  ? "bg-teal-400/25 text-teal-200 border-teal-400/50 font-bold"
                  : "bg-[#060913]/80 text-[#9db0d1] border-white/10 hover:text-white"
              }`}
            >
              &ge;{fmtUsd(preset)}
            </button>
          ))}
        </div>

        {/* KPI Cards */}
        {d && (
          <div className="grid grid-cols-2 gap-1 text-[9.5px] font-mono">
            <div className="px-2 py-1 rounded bg-[#060913]/80 border border-white/[0.08] space-y-0.5">
              <div className="flex justify-between text-[#8b94a8]">
                <span>Imb &plusmn;{d.bandPct}%</span>
                <span>
                  <b className="text-[#00e5a8]">{bidPct.toFixed(0)}%</b> :{" "}
                  <b className="text-[#ff6b81]">{askPct.toFixed(0)}%</b>
                </span>
              </div>
              <div className="h-1.5 w-full rounded-full bg-[#ff4d6d]/35 overflow-hidden flex">
                <div className="h-full bg-[#00e5a8]" style={{ width: `${bidPct}%` }} />
              </div>
              <div className="flex justify-between text-[8.5px] text-[#9db0d1]">
                <span>B {fmtUsd(imb?.bidUsd || 0)}</span>
                <span>A {fmtUsd(imb?.askUsd || 0)}</span>
              </div>
            </div>

            <div className="px-2 py-1 rounded bg-[#060913]/80 border border-white/[0.08] space-y-0.5">
              <div className="flex justify-between text-[#8b94a8]">
                <span>Open {filteredOpen.length}</span>
                <span className={d.wallStructure.includes("selling") ? "text-[#ff8aa6]" : "text-[#00e5a8]"}>
                  {d.wallStructure.split(" · ")[0]}
                </span>
              </div>
              <div className="text-[8.5px] text-[#cbd5e1] truncate">
                Largest:{" "}
                {d.largestWall ? (
                  <b className={d.largestWall.side === "bid" ? "text-[#00e5a8]" : "text-[#ff8aa6]"}>
                    {fmtUsd(d.largestWall.remainingUsd)} @ {fmtPx(d.largestWall.price, s.pxStep, s.pxDec)}
                  </b>
                ) : (
                  "--"
                )}
              </div>
              <div className="text-[8.5px] text-[#64789c]">
                1h +{d.placed1h} placed · -{d.cancelled1h} cancel
              </div>
            </div>
          </div>
        )}

        {/* By-Exchange Net Summary */}
        {d && d.byExchange.length > 0 && (
          <div className="flex gap-1 overflow-x-auto pb-0.5 text-[8.5px] font-mono">
            {d.byExchange.slice(0, 6).map((ex) => {
              const netPos = ex.netUsd >= 0;
              return (
                <button
                  key={`${ex.exchange}:${ex.marketType}`}
                  onClick={() => {
                    const nextEx = s.exchange.toLowerCase() === ex.exchange.toLowerCase() ? "all" : ex.exchange;
                    s.setFilterState({ bookmapExchange: nextEx });
                    window.setTimeout(() => void loadWhaleBookmap(true), 10);
                  }}
                  className={`px-1.5 py-0.5 rounded border shrink-0 transition ${
                    s.exchange.toLowerCase() === ex.exchange.toLowerCase()
                      ? "bg-sky-500/20 border-sky-400/50 text-white"
                      : "bg-[#060913]/80 border-white/10 text-[#9db0d1] hover:border-white/25"
                  }`}
                  title={`${ex.exchange} ${ex.marketType}: Bids ${fmtUsd(ex.bidUsd)} vs Asks ${fmtUsd(ex.askUsd)} (${ex.count} orders)`}
                >
                  <b className="text-[#eef4ff]">{exTag(ex.exchange)}</b>{" "}
                  <span className={netPos ? "text-[#00e5a8]" : "text-[#ff8aa6]"}>
                    {netPos ? "+" : "-"}{fmtUsd(Math.abs(ex.netUsd))}
                  </span>
                </button>
              );
            })}
          </div>
        )}
      </div>

      {/* Main Content List */}
      <div className="flex-1 overflow-y-auto p-1.5 font-mono text-[10px]">
        {view === "cg_book" ? (
          <div className="space-y-0.5">
            <div className="grid grid-cols-12 px-1.5 py-0.5 text-[8.5px] text-[#64789c] uppercase tracking-wider">
              <span className="col-span-5">Price · Venue</span>
              <span className="col-span-3 text-right">Size</span>
              <span className="col-span-2 text-right">Dist</span>
              <span className="col-span-2 text-right">Age</span>
            </div>

            {asks.map((w) => {
              const barPct = Math.min(100, Math.round((w.remainingUsd / maxBarUsd) * 100));
              const isSel = s.selectedId === w.id;
              return (
                <div
                  key={w.id}
                  onClick={() => handleSelectWall(w)}
                  className={`relative overflow-hidden grid grid-cols-12 items-center px-1.5 py-1 rounded cursor-pointer border transition ${
                    isSel ? "border-[#ff4d6d] bg-[#ff4d6d]/15" : "border-white/[0.04] hover:border-[#ff4d6d]/40"
                  }`}
                >
                  <div
                    className="absolute inset-y-0 right-0 bg-[#ff3b6b]/20 pointer-events-none"
                    style={{ width: `${barPct}%` }}
                  />
                  <span className="col-span-5 relative z-10 flex items-center gap-1 min-w-0">
                    <span className="px-1 py-[0.5px] rounded bg-white/10 text-[8px] text-[#cbd5e1] shrink-0">
                      {exTag(w.exchange)} {w.marketType === "Spot" ? "S" : "P"}
                    </span>
                    <b className="text-[#ff8aa6] truncate">{fmtPx(w.price, s.pxStep, s.pxDec)}</b>
                  </span>
                  <span className="col-span-3 relative z-10 text-right font-bold text-[#ffe4e6]">
                    {fmtUsd(w.remainingUsd)}
                  </span>
                  <span className="col-span-2 relative z-10 text-right text-[#ff8aa6]/90">
                    {w.distPct >= 0 ? "+" : ""}{w.distPct.toFixed(1)}%
                  </span>
                  <span className="col-span-2 relative z-10 text-right text-[#9db0d1]">
                    {fmtAgeCompact(w.ageSec)}
                  </span>
                </div>
              );
            })}

            {/* Center Spot Divider */}
            <div className="my-1 px-2 py-1 rounded bg-[#0f172a] border border-amber-400/35 flex items-center justify-between text-[10px]">
              <span className="text-[#9db0d1] font-sans">Last Spot</span>
              <b className="text-amber-300">
                {s.sym} {d ? fmtPx(d.lastPrice, s.pxStep, s.pxDec) : "--"}
              </b>
              <span className="text-[8.5px] text-[#64789c]">
                {asks.length}A · {bids.length}B
              </span>
            </div>

            {bids.map((w) => {
              const barPct = Math.min(100, Math.round((w.remainingUsd / maxBarUsd) * 100));
              const isSel = s.selectedId === w.id;
              return (
                <div
                  key={w.id}
                  onClick={() => handleSelectWall(w)}
                  className={`relative overflow-hidden grid grid-cols-12 items-center px-1.5 py-1 rounded cursor-pointer border transition ${
                    isSel ? "border-[#00e5a8] bg-[#00e5a8]/15" : "border-white/[0.04] hover:border-[#00e5a8]/40"
                  }`}
                >
                  <div
                    className="absolute inset-y-0 right-0 bg-[#00e5a8]/20 pointer-events-none"
                    style={{ width: `${barPct}%` }}
                  />
                  <span className="col-span-5 relative z-10 flex items-center gap-1 min-w-0">
                    <span className="px-1 py-[0.5px] rounded bg-white/10 text-[8px] text-[#cbd5e1] shrink-0">
                      {exTag(w.exchange)} {w.marketType === "Spot" ? "S" : "P"}
                    </span>
                    <b className="text-[#00e5a8] truncate">{fmtPx(w.price, s.pxStep, s.pxDec)}</b>
                  </span>
                  <span className="col-span-3 relative z-10 text-right font-bold text-[#d1fae5]">
                    {fmtUsd(w.remainingUsd)}
                  </span>
                  <span className="col-span-2 relative z-10 text-right text-[#00e5a8]/90">
                    {w.distPct >= 0 ? "+" : ""}{w.distPct.toFixed(1)}%
                  </span>
                  <span className="col-span-2 relative z-10 text-right text-[#9db0d1]">
                    {fmtAgeCompact(w.ageSec)}
                  </span>
                </div>
              );
            })}

            {asks.length === 0 && bids.length === 0 && (
              <div className="py-8 text-center text-[#64789c] font-sans text-[11px]">
                No open resting walls &ge; {fmtUsd(s.minUsd)} matching filters.
              </div>
            )}
          </div>
        ) : (
          <div className="space-y-1">
            {filteredHistory.slice(0, 120).map((w) => {
              const isBid = w.side === "bid";
              return (
                <div
                  key={w.id}
                  onClick={() => handleSelectWall(w)}
                  className="px-2 py-1.5 rounded bg-[#0f172a]/75 border border-sky-400/[0.10] hover:border-sky-400/40 cursor-pointer space-y-0.5"
                >
                  <div className="flex items-center justify-between gap-1">
                    <div className="flex items-center gap-1">
                      <span className={`px-1 py-[0.5px] rounded text-[8.5px] font-bold ${
                        isBid ? "bg-[#00e5a8]/15 text-[#00e5a8]" : "bg-[#ff3b6b]/15 text-[#ff8aa6]"
                      }`}>
                        {exTag(w.exchange)} {w.marketType} {isBid ? "BID" : "ASK"}
                      </span>
                      <b className="text-[#eef4ff]">{fmtPx(w.price, s.pxStep, s.pxDec)}</b>
                      <span className="text-[8.5px] text-[#64789c]">
                        {w.distPct >= 0 ? "+" : ""}{w.distPct.toFixed(1)}%
                      </span>
                    </div>
                    <span className={`px-1 py-[0.5px] rounded text-[8px] font-bold ${
                      w.status === "Filled"
                        ? "bg-emerald-400/20 text-emerald-200"
                        : "bg-slate-500/20 text-slate-300"
                    }`}>
                      {w.status}
                    </span>
                  </div>
                  <div className="flex items-center justify-between text-[9px] text-[#9db0d1]">
                    <span>
                      Init <b className="text-[#eef4ff]">{fmtUsd(w.initialUsd || w.usd)}</b>
                      {w.filledUsd > 0 ? <> · Fill <b className="text-[#00e5a8]">{fmtUsd(w.filledUsd)}</b> ({w.fillCount})</> : null}
                    </span>
                    <span className="text-[#64789c]">Dur {fmtAgeCompact(w.ageSec)}</span>
                  </div>
                </div>
              );
            })}
            {(!d?.historyWalls || d.historyWalls.length === 0) && (
              <div className="py-8 text-center text-[#64789c] font-sans text-[11px]">
                No finished/cancelled walls &ge; {fmtUsd(s.minUsd)} in this window.
              </div>
            )}
          </div>
        )}
      </div>
    </div>
  );
});
