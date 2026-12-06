import React, { useMemo, useState } from "react";
import {
  ColumnDef,
  flexRender,
  getCoreRowModel,
  getFilteredRowModel,
  getPaginationRowModel,
  getSortedRowModel,
  SortingState,
  useReactTable,
} from "@tanstack/react-table";
import { AnimatePresence, motion } from "framer-motion";
import {
  ArrowDownUp,
  ChevronDown,
  ChevronUp,
  Download,
  Maximize2,
  Minimize2,
  RefreshCw,
  Search,
  Sparkles,
  X,
} from "lucide-react";
import { useShallow } from "zustand/react/shallow";
import { ChartController } from "../charts/LegendChartEngine";
import { loadAll, loadLiveEngine, loadQuantTelemetry, toggleExecutionSwitch } from "../services/wsManager";
import { useTerminalStore } from "../store/terminalStore";
import { FpSignal, IcebergOrderEvent, isFxSym, SignalStudyMetric, WallRow } from "../types/terminal";
import { fmtPx, fmtUsd } from "../utils/formatters";

interface Props {
  chartCtrl: React.MutableRefObject<ChartController | null>;
}

function SortableTable<T extends object>({
  data,
  columns,
  pageSize = 25,
  onRowClick,
}: {
  data: T[];
  columns: ColumnDef<T, any>[];
  pageSize?: number;
  onRowClick?: (row: T) => void;
}) {
  const [sorting, setSorting] = useState<SortingState>([]);
  const table = useReactTable({
    data,
    columns,
    state: { sorting },
    onSortingChange: setSorting,
    getCoreRowModel: getCoreRowModel(),
    getSortedRowModel: getSortedRowModel(),
    getFilteredRowModel: getFilteredRowModel(),
    getPaginationRowModel: getPaginationRowModel(),
    initialState: { pagination: { pageSize } },
  });

  return (
    <div className="flex flex-col h-full min-h-0">
      <div className="overflow-auto flex-1">
        <table className="w-full text-left border-collapse text-[11px] font-mono">
          <thead className="sticky top-0 bg-[#0a101d] z-10 border-b border-sky-400/[0.14] text-[#64789c] uppercase text-[10px]">
            {table.getHeaderGroups().map((hg) => (
              <tr key={hg.id}>
                {hg.headers.map((header) => (
                  <th
                    key={header.id}
                    onClick={header.column.getToggleSortingHandler()}
                    className="px-2.5 py-1.5 font-semibold cursor-pointer select-none hover:text-[#eef4ff] whitespace-nowrap"
                  >
                    <span className="inline-flex items-center gap-1">
                      {flexRender(header.column.columnDef.header, header.getContext())}
                      <ArrowDownUp className="w-2.5 h-2.5 opacity-50" />
                    </span>
                  </th>
                ))}
              </tr>
            ))}
          </thead>
          <tbody className="divide-y divide-sky-400/[0.07]">
            {table.getRowModel().rows.length === 0 ? (
              <tr>
                <td colSpan={columns.length} className="py-6 text-center text-[#64789c] font-sans">
                  No matching records.
                </td>
              </tr>
            ) : (
              table.getRowModel().rows.map((row) => (
                <tr
                  key={row.id}
                  onClick={() => onRowClick?.(row.original)}
                  className="hover:bg-sky-500/[0.08] cursor-pointer transition-colors"
                >
                  {row.getVisibleCells().map((cell) => (
                    <td key={cell.id} className="px-2.5 py-1.5 whitespace-nowrap text-[#eef4ff]">
                      {flexRender(cell.column.columnDef.cell, cell.getContext())}
                    </td>
                  ))}
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>

      {table.getPageCount() > 1 && (
        <div className="flex items-center justify-between px-3 py-1 bg-[#0a101d] border-t border-sky-400/[0.12] text-[10px] text-[#9db0d1] shrink-0">
          <span>
            Page {table.getState().pagination.pageIndex + 1} of {table.getPageCount()} ({data.length} rows)
          </span>
          <div className="flex items-center gap-1">
            <button
              onClick={() => table.previousPage()}
              disabled={!table.getCanPreviousPage()}
              className="px-2 py-0.5 rounded bg-white/[0.05] disabled:opacity-35 hover:bg-white/10"
            >
              Prev
            </button>
            <button
              onClick={() => table.nextPage()}
              disabled={!table.getCanNextPage()}
              className="px-2 py-0.5 rounded bg-white/[0.05] disabled:opacity-35 hover:bg-white/10"
            >
              Next
            </button>
          </div>
        </div>
      )}
    </div>
  );
}

export const BottomAnalyticsDrawer = React.memo(function BottomAnalyticsDrawer(props: Props) {
  const { chartCtrl } = props;
  const s = useTerminalStore(useShallow((state) => ({
    activeTierTf: state.activeTierTf, clearLevelHighlights: state.clearLevelHighlights, conf: state.conf, data: state.data, drawerOpen: state.drawerOpen,
    drawerTall: state.drawerTall, focusIcebergLevel: state.focusIcebergLevel, gexData: state.gexData, iceEvents: state.iceEvents,
    iceStatusFilter: state.iceStatusFilter, iceThreshUsd: state.iceThreshUsd, iceVenue: state.iceVenue, liveEngine: state.liveEngine,
    liveTradeModeFilter: state.liveTradeModeFilter, pinLevel: state.pinLevel, quantData: state.quantData, quantLoading: state.quantLoading,
    selectedConfKey: state.selectedConfKey, setDrawer: state.setDrawer, setDrawerTall: state.setDrawerTall, setFilterState: state.setFilterState,
    setSym: state.setSym, showLadderPreview: state.showLadderPreview, sigData: state.sigData, sigFilter: state.sigFilter,
    sigSearch: state.sigSearch, studioTab: state.studioTab, sym: state.sym, tf: state.tf,
    wallFilter: state.wallFilter, wallSearch: state.wallSearch,
  })));

  const signals: FpSignal[] = useMemo(() => {
    const raw: FpSignal[] = s.sigData?.signals || [];
    return raw.filter((sig) => {
      if (s.sigFilter !== "all") {
        if (s.sigFilter === "buy" || s.sigFilter === "sell") {
          if (sig.side !== s.sigFilter) return false;
        } else if (sig.t !== s.sigFilter) {
          return false;
        }
      }
      if (s.sigSearch.trim()) {
        const q = s.sigSearch.trim().toLowerCase();
        return (
          sig.title.toLowerCase().includes(q) ||
          sig.detail.toLowerCase().includes(q) ||
          sig.utc.toLowerCase().includes(q)
        );
      }
      return true;
    });
  }, [s.sigData, s.sigFilter, s.sigSearch]);

  const studyRows: SignalStudyMetric[] = useMemo(() => {
    const raw = s.sigData?.study;
    if (!raw) return [];
    return Array.isArray(raw) ? raw : Object.values(raw);
  }, [s.sigData?.study]);

  const walls: WallRow[] = useMemo(() => {
    const raw: WallRow[] = s.data?.walls || [];
    return raw.filter((w) => {
      if (s.wallFilter === "ACTIVE" || s.wallFilter === "SWEPT") {
        if (w.status !== s.wallFilter) return false;
      } else if (s.wallFilter === "major" && !w.is_major) {
        return false;
      }
      if (s.wallSearch.trim()) {
        const q = s.wallSearch.trim().toLowerCase();
        return (
          fmtPx(w.price).toLowerCase().includes(q) ||
          w.reaction.toLowerCase().includes(q) ||
          w.side.toLowerCase().includes(q)
        );
      }
      return true;
    });
  }, [s.data, s.wallFilter, s.wallSearch]);

  const signalCols = useMemo<ColumnDef<FpSignal, any>[]>(() => [
    {
      accessorKey: "utc",
      header: "Time UTC",
      cell: (info) => <span className="text-[#9db0d1]">{String(info.getValue()).slice(5, 16)}</span>,
    },
    {
      accessorKey: "t",
      header: "Signal",
      cell: (info) => (
        <span className="px-1.5 py-0.5 rounded bg-sky-500/15 text-sky-300 font-bold uppercase text-[9.5px]">
          {info.row.original.short}
        </span>
      ),
    },
    {
      accessorKey: "side",
      header: "Side",
      cell: (info) => (
        <span className={info.getValue() === "buy" ? "text-[#00e5a8] font-bold" : "text-[#ff3b6b] font-bold"}>
          {String(info.getValue()).toUpperCase()}
        </span>
      ),
    },
    {
      accessorKey: "price",
      header: "Price",
      cell: (info) => fmtPx(Number(info.getValue())),
    },
    {
      accessorKey: "deltaPct",
      header: "Delta%",
      cell: (info) => {
        const v = Number(info.getValue());
        return <span className={v >= 0 ? "text-[#00e5a8]" : "text-[#ff3b6b]"}>{v.toFixed(1)}%</span>;
      },
    },
    {
      accessorKey: "fwd4Pct",
      header: "4-Bar%",
      cell: (info) => {
        const v = info.getValue();
        if (v == null) return "--";
        return <span className={v >= 0 ? "text-[#00e5a8]" : "text-[#ff3b6b]"}>{v >= 0 ? "+" : ""}{Number(v).toFixed(2)}%</span>;
      },
    },
    {
      accessorKey: "fwd12Pct",
      header: "12-Bar%",
      cell: (info) => {
        const v = info.getValue();
        if (v == null) return "--";
        return <span className={v >= 0 ? "text-[#00e5a8]" : "text-[#ff3b6b]"}>{v >= 0 ? "+" : ""}{Number(v).toFixed(2)}%</span>;
      },
    },
    {
      accessorKey: "title",
      header: "Diagnosis",
      cell: (info) => <span className="font-sans text-[#9db0d1] truncate max-w-[260px] inline-block">{info.getValue()}</span>,
    },
  ], []);

  const wallCols = useMemo<ColumnDef<WallRow, any>[]>(() => [
    {
      accessorKey: "side",
      header: "Side",
      cell: (info) => (
        <span className={info.getValue() === "short" ? "text-[#ff3b6b] font-bold" : "text-[#00e5a8] font-bold"}>
          {String(info.getValue()).toUpperCase()}
        </span>
      ),
    },
    { accessorKey: "tier", header: "Tier" },
    {
      accessorKey: "price",
      header: "Price",
      cell: (info) => <span className="font-bold">{fmtPx(Number(info.getValue()))}</span>,
    },
    {
      accessorKey: "peak_usd",
      header: "Peak Liq",
      cell: (info) => <span className="text-amber-300 font-bold">{fmtUsd(Number(info.getValue()))}</span>,
    },
    {
      accessorKey: "dist_pct",
      header: "Dist%",
      cell: (info) => `${Number(info.getValue()).toFixed(2)}%`,
    },
    {
      accessorKey: "status",
      header: "Status",
      cell: (info) => (
        <span className={`px-1.5 py-0.5 rounded text-[9.5px] font-bold ${
          info.getValue() === "ACTIVE" ? "bg-[#00e5a8]/15 text-[#00e5a8]" : "bg-white/5 text-[#9db0d1]"
        }`}>
          {info.getValue()}
        </span>
      ),
    },
    {
      accessorKey: "reaction",
      header: "Reaction",
      cell: (info) => <span className="text-[#9db0d1]">{info.getValue()}</span>,
    },
    {
      accessorKey: "bounce_pct",
      header: "Bounce%",
      cell: (info) => `${Number(info.getValue()).toFixed(2)}%`,
    },
  ], []);

  const iceCols = useMemo<ColumnDef<IcebergOrderEvent, any>[]>(() => [
    {
      accessorKey: "lastTs",
      header: "Last Seen",
      cell: (info) => new Date(Number(info.getValue())).toISOString().slice(11, 19),
    },
    {
      accessorKey: "venue",
      header: "Venue",
      cell: (info) => <span className="uppercase font-bold text-sky-300">{info.getValue()}</span>,
    },
    {
      accessorKey: "side",
      header: "Side",
      cell: (info) => (
        <span className={info.getValue() === "buy" ? "text-cyan-300 font-bold" : "text-fuchsia-300 font-bold"}>
          {String(info.getValue()).toUpperCase()}
        </span>
      ),
    },
    { accessorKey: "kind", header: "Pattern" },
    {
      accessorKey: "bucketPrice",
      header: "Bucket Px",
      cell: (info) => fmtPx(Number(info.getValue())),
    },
    {
      accessorKey: "totalUsd",
      header: "Total USD",
      cell: (info) => <span className="font-bold text-amber-300">{fmtUsd(Number(info.getValue()))}</span>,
    },
    { accessorKey: "fills", header: "Fills" },
    {
      accessorKey: "hiddenMult",
      header: "Hidden x",
      cell: (info) => `${Number(info.getValue() || 0).toFixed(1)}x`,
    },
    { accessorKey: "status", header: "Status" },
  ], []);

  const exportWallsCsv = () => {
    const hdr = ["side", "tier", "price", "peak_usd", "dist_pct", "status", "reaction", "bounce_pct", "start_utc"];
    const lines = [hdr.join(",")];
    for (const w of walls) {
      lines.push([w.side, w.tier, w.price, w.peak_usd, w.dist_pct, w.status, `"${w.reaction}"`, w.bounce_pct, w.start_utc].join(","));
    }
    const blob = new Blob([lines.join("\n")], { type: "text/csv" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = `${s.sym}_liq_walls.csv`;
    a.click();
  };

  const le = s.liveEngine || {};
  const pnl = le.pnl_summary || {};
  const gex = s.gexData;
  const maxAbsGex = useMemo(() => {
    if (!gex?.strikes?.length) return 1;
    return gex.strikes.reduce((m, r) => Math.max(m, Math.abs(r.netGex)), 1);
  }, [gex]);

  const dbTrades = useMemo(() => {
    const rows: any[] = le.db_trades || [];
    if (s.liveTradeModeFilter === "ALL") return rows;
    return rows.filter((r) => String(r.mode || "DRY").toUpperCase() === s.liveTradeModeFilter);
  }, [le.db_trades, s.liveTradeModeFilter]);

  const filteredIceEvents = useMemo(() => {
    return s.iceEvents.filter((e) => {
      if (e.totalUsd < s.iceThreshUsd) return false;
      if (s.iceVenue !== "all" && e.venue !== s.iceVenue) return false;
      if (s.iceStatusFilter === "ACTIVE" && e.status !== "ACTIVE") return false;
      return true;
    });
  }, [s.iceEvents, s.iceThreshUsd, s.iceVenue, s.iceStatusFilter]);

  const q = s.quantData;
  const fxActive = isFxSym(s.sym);
  const pxDec = s.data?.priceDecimals;
  const pxStep = s.data?.priceStep;

  return (
    <AnimatePresence initial={false}>
      <motion.section
        inert={!s.drawerOpen}
        aria-label="Analytics workspace"
        initial={false}
        animate={{ height: s.drawerOpen ? (s.drawerTall ? 430 : 272) : 0 }}
        transition={{ duration: 0.18, ease: "easeOut" }}
        className={`analytics-drawer ${
          s.drawerOpen ? "" : "pointer-events-none"
        }`}
      >
        {/* Drawer Header Bar */}
        <div className="flex items-center justify-between px-3 py-1.5 bg-[#0f172a]/90 border-b border-sky-400/[0.12] shrink-0">
          <div className="flex items-center gap-1.5 overflow-x-auto">
            {([
              ["signals", `Signals & FIN 0x (${signals.length})`],
              ["walls", `Liq Wall Ledger (${walls.length})`],
              ["conf", `Multi-TF Conf & GEX`],
              ["icebergs", `Icebergs Audit (${filteredIceEvents.length})`],
              ["quant", `Quant Desk (${q?.regime?.label || "Equations"})`],
              ["live", `ML Live Engine (${(le.active_setups || []).length})`],
            ] as const).map(([id, label]) => (
              <button
                key={id}
                onClick={() => s.setDrawer(s.studioTab !== id, id)}
                className={`px-2.5 py-1 rounded-lg text-[11px] font-semibold transition border whitespace-nowrap ${
                  s.studioTab === id
                    ? "bg-sky-500/20 text-sky-200 border-sky-400/45"
                    : "bg-white/[0.03] text-[#9db0d1] border-transparent hover:bg-white/[0.06]"
                }`}
              >
                {label}
              </button>
            ))}
          </div>

          <div className="flex items-center gap-1.5 shrink-0">
            <button
              onClick={() => s.setDrawerTall(!s.drawerTall)}
              className="p-1 rounded-md text-[#9db0d1] hover:text-[#eef4ff] hover:bg-white/[0.06]"
              title={s.drawerTall ? "Compact Drawer" : "Expand Drawer"}
            >
              {s.drawerTall ? <Minimize2 className="w-3.5 h-3.5" /> : <Maximize2 className="w-3.5 h-3.5" />}
            </button>
            <button
              onClick={() => s.setDrawer(false)}
              className="p-1 rounded-md text-[#9db0d1] hover:text-[#eef4ff] hover:bg-white/[0.06]"
              title="Close Drawer"
            >
              <X className="w-3.5 h-3.5" />
            </button>
          </div>
        </div>

        {/* TAB 1: SIGNALS & FIN 0X */}
        <div className={`${s.studioTab === "signals" ? "flex" : "hidden"} flex-col flex-1 min-h-0`}>
          <div className="flex items-center justify-between gap-2 px-3 py-1.5 bg-[#060913]/50 border-b border-sky-400/[0.08] shrink-0 flex-wrap">
            <div className="flex items-center gap-1">
              {["all", "buy", "sell", "lqb", "lqr", "krj", "ofb", "fin", "abs", "trap", "exh", "div", "sdiv"].map((f) => (
                <button
                  key={f}
                  onClick={() => s.setFilterState({ sigFilter: f })}
                  className={`px-2 py-0.5 rounded text-[10px] font-bold uppercase ${
                    s.sigFilter === f ? "bg-sky-500 text-white" : "bg-white/[0.04] text-[#9db0d1] hover:text-[#eef4ff]"
                  }`}
                >
                  {f}
                </button>
              ))}
            </div>
            <div className="flex items-center gap-2">
              {studyRows.slice(0, 4).map((st) => (
                <span key={st.type} className="hidden xl:inline-flex items-center gap-1 px-1.5 py-0.5 rounded bg-white/[0.04] text-[9.5px] font-mono text-[#9db0d1]">
                  <strong className="text-sky-300">{st.short}</strong>
                  <span>{st.win12Pct != null ? `${st.win12Pct.toFixed(0)}% win` : "--"}</span>
                </span>
              ))}
              <div className="flex items-center gap-1 px-2 py-0.5 rounded bg-[#060913] border border-sky-400/[0.16]">
                <Search className="w-3 h-3 text-[#64789c]" />
                <input
                  value={s.sigSearch}
                  onChange={(e) => s.setFilterState({ sigSearch: e.target.value })}
                  placeholder="Filter signals..."
                  className="bg-transparent text-[10.5px] text-[#eef4ff] placeholder-[#64789c] focus:outline-none w-28"
                />
              </div>
            </div>
          </div>

          <div className="flex-1 min-h-0">
            <SortableTable
              data={signals}
              columns={signalCols}
              onRowClick={(sig) => {
                useTerminalStore.setState({ selectedSigIdx: sig.i, ...(sig.t === "lqb" || sig.t === "lqr" || sig.t === "krj" || sig.t === "ofb" ? { customHudText: null } : {}) });
                if (sig.ladder) {
                  s.showLadderPreview(sig.ladder, `${s.sym} @ ${sig.utc}`, "SIGNAL BAR", sig.printStr || null);
                }
                const candles = s.data?.candles || [];
                if (candles.length) {
                  const fromTs = sig.ts - 30 * (s.data?.barMinutes || 15) * 60;
                  const toTs = sig.ts + 30 * (s.data?.barMinutes || 15) * 60;
                  chartCtrl.current?.focusRange(fromTs, toTs);
                }
              }}
            />
          </div>
        </div>

        {/* TAB 2: LIQ WALL LEDGER */}
        <div className={`${s.studioTab === "walls" ? "flex" : "hidden"} flex-col flex-1 min-h-0`}>
          <div className="flex items-center justify-between gap-2 px-3 py-1.5 bg-[#060913]/50 border-b border-sky-400/[0.08] shrink-0">
            <div className="flex items-center gap-1">
              {["all", "ACTIVE", "SWEPT", "major"].map((f) => (
                <button
                  key={f}
                  onClick={() => s.setFilterState({ wallFilter: f })}
                  className={`px-2 py-0.5 rounded text-[10px] font-bold uppercase ${
                    s.wallFilter === f ? "bg-sky-500 text-white" : "bg-white/[0.04] text-[#9db0d1]"
                  }`}
                >
                  {f}
                </button>
              ))}
            </div>
            <div className="flex items-center gap-2">
              <div className="flex items-center gap-1 px-2 py-0.5 rounded bg-[#060913] border border-sky-400/[0.16]">
                <Search className="w-3 h-3 text-[#64789c]" />
                <input
                  value={s.wallSearch}
                  onChange={(e) => s.setFilterState({ wallSearch: e.target.value })}
                  placeholder="Price or reaction..."
                  className="bg-transparent text-[10.5px] text-[#eef4ff] placeholder-[#64789c] focus:outline-none w-28"
                />
              </div>
              <button
                onClick={exportWallsCsv}
                className="inline-flex items-center gap-1 px-2 py-0.5 rounded bg-sky-500/15 text-sky-200 border border-sky-400/30 text-[10px] font-bold"
              >
                <Download className="w-3 h-3" />
                CSV
              </button>
            </div>
          </div>

          <div className="flex-1 min-h-0">
            <SortableTable
              data={walls}
              columns={wallCols}
              onRowClick={(w) => {
                s.pinLevel(`wall:${w.side}:${w.price}`, w.price, w.side, `WALL ${w.tier}`, w.peak_usd, [s.tf]);
                chartCtrl.current?.redraw();
              }}
            />
          </div>
        </div>

        {/* TAB 3: MULTI-TF CONFLUENCE & LIVE OPTIONS GEX (id="confPanel" always mounted) */}
        <div
          id="confPanel"
          className={`${s.studioTab === "conf" ? "grid" : "hidden"} grid-cols-1 lg:grid-cols-2 gap-3 p-3 flex-1 min-h-0 overflow-y-auto`}
        >
          {/* Left: Multi-TF Confluence */}
          <div className="space-y-2.5">
            <div className="flex items-center justify-between">
              <h3 className="text-[11.5px] font-bold text-[#eef4ff] uppercase tracking-wider">
                Multi-TF Confluence Zones ({(s.conf?.confluences || []).length})
              </h3>
              <button
                onClick={() => { s.clearLevelHighlights(); chartCtrl.current?.redraw(); }}
                className="text-[10px] px-2 py-0.5 rounded bg-white/[0.05] text-[#9db0d1] hover:text-[#eef4ff]"
              >
                Clear Pins
              </button>
            </div>

            <div className="grid grid-cols-1 sm:grid-cols-2 gap-1.5">
              {(s.conf?.confluences || []).map((z: any, i: number) => {
                const key = `${z.side}:${Math.round(z.price * 10000)}`;
                const active = s.selectedConfKey === key;
                return (
                  <button
                    key={i}
                    onClick={() => {
                      (window as any).selectConfluenceZone?.(z.price, z.side, (z.tfs || []).join("+"), z.combinedUsd);
                    }}
                    className={`flex items-center justify-between px-2.5 py-2 rounded-xl border text-left transition ${
                      active
                        ? "bg-sky-500/20 border-sky-400 text-[#eef4ff]"
                        : "bg-[#0f172a]/80 border-sky-400/[0.12] hover:border-sky-400/35"
                    }`}
                  >
                    <div>
                      <div className="font-mono font-bold text-[12px] text-[#eef4ff]">${fmtPx(z.price)}</div>
                      <div className="text-[9.5px] text-[#64789c]">{(z.tfs || []).join(" + ")}</div>
                    </div>
                    <div className="text-right font-mono">
                      <div className={`text-[10.5px] font-bold ${z.side === "short" ? "text-[#ff5c84]" : "text-[#00e5a8]"}`}>
                        {String(z.side).toUpperCase()}
                      </div>
                      <div className="text-[10.5px] text-amber-300 font-bold">{fmtUsd(z.combinedUsd)}</div>
                    </div>
                  </button>
                );
              })}
            </div>

            <div className="flex items-center gap-1.5 pt-1">
              {(["15m", "1h", "4h"] as const).map((tf) => {
                const info = s.conf?.timeframes?.[tf];
                const topS = info?.topShorts?.[0];
                const topL = info?.topLongs?.[0];
                return (
                  <div key={tf} className="flex-1 p-2 rounded-xl bg-[#060913]/75 border border-sky-400/[0.12] text-[10px]">
                    <button
                      type="button"
                      aria-pressed={s.activeTierTf === tf}
                      title={`Highlight ${tf.toUpperCase()} tiers on the current chart`}
                      onClick={() => (window as any).selectTierTimeframe?.(tf)}
                      className="block font-bold text-sky-300 cursor-pointer hover:underline mb-1"
                    >
                      {tf.toUpperCase()} Tiers
                    </button>
                    {topS && (
                      <div
                        onClick={() => (window as any).selectTierLevel?.(tf, "short", topS.price, topS.peak_usd)}
                        className="font-mono text-[#ff8aa6] cursor-pointer hover:underline truncate"
                      >
                        S {fxActive ? "" : "$"}{fmtPx(topS.price, pxStep, pxDec)} ({fmtUsd(topS.peak_usd)})
                      </div>
                    )}
                    {topL && (
                      <div
                        onClick={() => (window as any).selectTierLevel?.(tf, "long", topL.price, topL.peak_usd)}
                        className="font-mono text-[#00e5a8] cursor-pointer hover:underline truncate"
                      >
                        L {fxActive ? "" : "$"}{fmtPx(topL.price, pxStep, pxDec)} ({fmtUsd(topL.peak_usd)})
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          </div>

          {/* Right: Live Options GEX Profile Matrix */}
          <div className="space-y-2 p-2.5 rounded-xl bg-[#060913]/70 border border-sky-400/[0.14]">
            <div className="flex items-center justify-between">
              <div className="flex items-center gap-1.5">
                <Sparkles className="w-3.5 h-3.5 text-fuchsia-300" />
                <span className="text-[11.5px] font-bold text-[#eef4ff]">Options GEX Levels</span>
              </div>
              {gex?.available ? (
                <span className={`px-2 py-0.5 rounded-full text-[9.5px] font-bold border ${
                  gex.regime?.startsWith("POSITIVE")
                    ? "bg-[#00e5a8]/15 text-[#00e5a8] border-[#00e5a8]/35"
                    : "bg-[#ff3b6b]/15 text-[#ff8aa6] border-[#ff3b6b]/35"
                }`}>
                  {gex.regime?.startsWith("POSITIVE") ? "POSITIVE GAMMA (Mean-Rev / Pinning)" : "NEGATIVE GAMMA (Volatility Amp)"}
                </span>
              ) : (
                <span className="text-[10px] text-[#64789c]">{gex?.reason || "No Options Chain"}</span>
              )}
            </div>

            {gex?.available && (
              <>
                <div className="grid grid-cols-3 sm:grid-cols-6 gap-1.5 text-[10px] font-mono">
                  <div className="px-2 py-1 rounded bg-[#0f172a] border border-fuchsia-400/25">
                    <div className="text-[#64789c] text-[9px]">FLIP</div>
                    <div className="font-bold text-fuchsia-300">{gex.gammaFlipPrice ? fmtPx(gex.gammaFlipPrice) : "--"}</div>
                  </div>
                  <div className="px-2 py-1 rounded bg-[#0f172a] border border-cyan-400/25">
                    <div className="text-[#64789c] text-[9px]">P1 +GEX</div>
                    <div className="font-bold text-cyan-300">{gex.p1Price ? fmtPx(gex.p1Price) : "--"}</div>
                  </div>
                  <div className="px-2 py-1 rounded bg-[#0f172a] border border-rose-400/25">
                    <div className="text-[#64789c] text-[9px]">N1 / ABS</div>
                    <div className="font-bold text-rose-300">{gex.n1Price ? fmtPx(gex.n1Price) : "--"}</div>
                  </div>
                  <div className="px-2 py-1 rounded bg-[#0f172a] border border-amber-400/25">
                    <div className="text-[#64789c] text-[9px]">1D MAX</div>
                    <div className="font-bold text-amber-300">{gex.oneDMax ? fmtPx(gex.oneDMax) : "--"}</div>
                  </div>
                  <div className="px-2 py-1 rounded bg-[#0f172a] border border-amber-400/25">
                    <div className="text-[#64789c] text-[9px]">1D MIN</div>
                    <div className="font-bold text-amber-300">{gex.oneDMin ? fmtPx(gex.oneDMin) : "--"}</div>
                  </div>
                  <div className="px-2 py-1 rounded bg-[#0f172a] border border-sky-400/25">
                    <div className="text-[#64789c] text-[9px]">MAX PAIN</div>
                    <div className="font-bold text-sky-300">{gex.maxPain ? fmtPx(gex.maxPain) : "--"}</div>
                  </div>
                </div>

                {/* Strike GEX Ladder Bars */}
                <div className="space-y-0.5 max-h-[115px] overflow-y-auto pr-1 font-mono text-[9.5px]">
                  {(gex.strikes || []).slice(0, 18).map((st) => {
                    const pct = Math.round((Math.abs(st.netGex) / maxAbsGex) * 100);
                    const pos = st.netGex >= 0;
                    return (
                      <div key={st.strike} className="grid grid-cols-[64px_1fr_72px] items-center gap-2">
                        <span className="text-[#eef4ff] font-bold">{fmtPx(st.strike)}</span>
                        <div className="h-2 bg-white/[0.04] rounded overflow-hidden">
                          <div
                            className={`h-full ${pos ? "bg-cyan-400/75" : "bg-[#ff3b6b]/75"}`}
                            style={{ width: `${Math.max(4, pct)}%` }}
                          />
                        </div>
                        <span className={`text-right ${pos ? "text-cyan-300" : "text-[#ff8aa6]"}`}>
                          {pos ? "+" : ""}{fmtUsd(st.netGex)}
                        </span>
                      </div>
                    );
                  })}
                </div>
              </>
            )}
          </div>
        </div>

        {/* TAB 4: ICEBERGS & DEEP TRADES AUDIT */}
        <div className={`${s.studioTab === "icebergs" ? "flex" : "hidden"} flex-col flex-1 min-h-0`}>
          <SortableTable
            data={filteredIceEvents}
            columns={iceCols}
            onRowClick={(ev) => {
              s.focusIcebergLevel(ev);
              chartCtrl.current?.redraw();
            }}
          />
        </div>

        {/* TAB 4B: INSTITUTIONAL QUANT DESK & FX MACRO EQUATIONS */}
        <div
          id="quantDeskPanel"
          className={`${s.studioTab === "quant" ? "flex" : "hidden"} flex-col flex-1 min-h-0 overflow-y-auto p-3 gap-2.5`}
        >
          <div className="flex items-center justify-between gap-2 flex-wrap">
            <div className="flex items-center gap-2 flex-wrap font-mono text-[11px]">
              <span className="px-2 py-0.5 rounded-md bg-cyan-500/15 text-cyan-200 border border-cyan-400/35 font-bold">
                {s.sym} · {q?.assetClass?.toUpperCase() || (fxActive ? "FOREX" : "CRYPTO/TRADFI")}
              </span>
              <span className={`px-2 py-0.5 rounded-md border font-bold ${
                q?.regime?.label?.includes("MEAN_REVERT")
                  ? "bg-emerald-500/15 text-emerald-200 border-emerald-400/35"
                  : q?.regime?.label?.includes("TREND")
                  ? "bg-sky-500/15 text-sky-200 border-sky-400/35"
                  : "bg-amber-500/15 text-amber-200 border-amber-400/35"
              }`}>
                {q?.regime?.label || (s.quantLoading ? "LOADING REGIME..." : "REGIME UNAVAILABLE")}
              </span>
              {q && (
                <span className="text-[#9db0d1] text-[10px]">
                  Spot {fxActive ? "" : "$"}{fmtPx(q.spotPrice, pxStep, q.priceDecimals ?? pxDec)} · {q.computeMs}ms
                </span>
              )}
              <span className="px-2 py-0.5 rounded bg-white/[0.04] border border-white/10 text-[9.5px] text-[#9db0d1]">
                DRY Quant Equations · No Auto-Punch
              </span>
            </div>
            <button
              id="refreshQuantBtn"
              onClick={() => void loadQuantTelemetry()}
              className="inline-flex items-center gap-1 px-2 py-1 rounded bg-sky-500/15 hover:bg-sky-500/25 border border-sky-400/30 text-[10px] font-bold text-sky-200"
            >
              <RefreshCw className={`w-3 h-3 ${s.quantLoading ? "animate-spin" : ""}`} />
              <span>Recompute</span>
            </button>
          </div>

          {!q?.ok ? (
            <div className="py-6 text-center text-[11px] text-[#64789c]">
              {s.quantLoading ? "Computing Garman-Klass, GJR-GARCH(1,1,1), Hurst R/S, Lo-MacKinlay VR(q), Avellaneda-Stoikov, VPIN, Kyle λ & Double-Barrier First-Passage models..." : "Quant data unavailable. Check the data API diagnostics and use Recompute to retry."}
            </div>
          ) : (
            <>
              <div className="grid grid-cols-1 lg:grid-cols-3 gap-2.5 text-[10.5px] font-mono">
                {/* Volatility Suite */}
                <div className="p-2 rounded-xl bg-[#060913]/80 border border-sky-400/[0.14] space-y-1">
                  <div className="font-sans font-bold text-cyan-200 text-[11px]">Conditional Volatility & Tail</div>
                  <div className="grid grid-cols-2 gap-x-3 gap-y-0.5 text-[10px]">
                    <span className="text-[#64789c]">Garman-Klass</span><b className="text-right text-[#eef4ff]">{q.volatility.sigmaGkBarPct.toFixed(4)}%</b>
                    <span className="text-[#64789c]">GJR-GARCH(1,1,1)</span><b className="text-right text-cyan-300">{q.volatility.gjrGarchBarPct.toFixed(4)}%</b>
                    <span className="text-[#64789c]">Ann Vol ({q.volatility.tradingDaysBasis}d)</span><b className="text-right text-[#eef4ff]">{q.volatility.annVolPct.toFixed(2)}%</b>
                    <span className="text-[#64789c]">Vol Ratio 1d/7d</span><b className="text-right text-amber-300">{q.volatility.volRatio1d7d.toFixed(2)}x</b>
                    <span className="text-[#64789c]">ATR%ile(60)</span><b className="text-right text-[#eef4ff]">{q.volatility.atrPercentile60.toFixed(1)}%</b>
                    <span className="text-[#64789c]">Excess Kurt / Skew</span><b className="text-right text-[#ff8aa6]">{q.volatility.excessKurtosis.toFixed(2)} / {q.volatility.skewness.toFixed(2)}</b>
                  </div>
                </div>

                {/* Persistence & OU */}
                <div className="p-2 rounded-xl bg-[#060913]/80 border border-sky-400/[0.14] space-y-1">
                  <div className="font-sans font-bold text-emerald-200 text-[11px]">Persistence, VR(q) & Mean-Reversion</div>
                  <div className="grid grid-cols-2 gap-x-3 gap-y-0.5 text-[10px]">
                    <span className="text-[#64789c]">Hurst Exponent H</span><b className="text-right text-[#00e5a8]">{q.regime.hurst != null ? q.regime.hurst.toFixed(3) : "N/A"}</b>
                    <span className="text-[#64789c]">Lo-MacKinlay VR(4)</span><b className="text-right text-[#eef4ff]">{q.regime.vr4 != null ? `${q.regime.vr4.toFixed(3)} (Z ${q.regime.vr4Z?.toFixed(2) ?? "--"})` : "N/A"}</b>
                    <span className="text-[#64789c]">Lo-MacKinlay VR(16)</span><b className="text-right text-[#eef4ff]">{q.regime.vr16 != null ? `${q.regime.vr16.toFixed(3)} (Z ${q.regime.vr16Z?.toFixed(2) ?? "--"})` : "N/A"}</b>
                    <span className="text-[#64789c]">OU Half-Life</span><b className="text-right text-cyan-300">{q.regime.ouHalfLife?.halfLifeBars != null ? `${q.regime.ouHalfLife.halfLifeBars.toFixed(1)}b (${q.regime.ouHalfLife.halfLifeHours?.toFixed(1) ?? "--"}h)` : "Non-Stationary"}</b>
                    <span className="text-[#64789c]">Day VWAP</span><b className="text-right text-[#eef4ff]">{fxActive ? "" : "$"}{fmtPx(q.regime.vwap, pxStep, q.priceDecimals ?? pxDec)}</b>
                    <span className="text-[#64789c]">VWAP Z-Score</span><b className={`text-right ${Math.abs(q.regime.vwapZScore) >= 2 ? "text-amber-300" : "text-[#eef4ff]"}`}>{q.regime.vwapZScore >= 0 ? "+" : ""}{q.regime.vwapZScore.toFixed(2)}σ</b>
                  </div>
                </div>

                {/* Microstructure & Avellaneda-Stoikov */}
                <div className="p-2 rounded-xl bg-[#060913]/80 border border-sky-400/[0.14] space-y-1">
                  <div className="font-sans font-bold text-amber-200 text-[11px]">Market-Maker Quote & Toxicity</div>
                  <div className="grid grid-cols-2 gap-x-3 gap-y-0.5 text-[10px]">
                    <span className="text-[#64789c]">A-S Reservation Px</span><b className="text-right text-[#eef4ff]">{fxActive ? "" : "$"}{fmtPx(q.microstructure.avellanedaStoikov.reservationPrice, pxStep, q.priceDecimals ?? pxDec)}</b>
                    <span className="text-[#64789c]">A-S Passive Bid</span><b className="text-right text-[#00e5a8]">{fxActive ? "" : "$"}{fmtPx(q.microstructure.avellanedaStoikov.optimalPassiveBid, pxStep, q.priceDecimals ?? pxDec)}</b>
                    <span className="text-[#64789c]">A-S Passive Ask</span><b className="text-right text-[#ff8aa6]">{fxActive ? "" : "$"}{fmtPx(q.microstructure.avellanedaStoikov.optimalPassiveAsk, pxStep, q.priceDecimals ?? pxDec)}</b>
                    <span className="text-[#64789c]">Kyle λ / $100K</span><b className="text-right text-[#eef4ff]">{q.microstructure.kyleLambdaBpsPer100k.toFixed(3)} bps</b>
                    <span className="text-[#64789c]">Roll / Quoted Spd</span><b className="text-right text-[#eef4ff]">{q.microstructure.rollSpreadBps.toFixed(2)} / {q.microstructure.quotedSpreadBps.toFixed(2)} bps</b>
                    <span className="text-[#64789c]">Bulk VPIN</span><b className={`text-right ${q.microstructure.vpinToxicity >= 0.7 ? "text-[#ff8aa6]" : "text-[#00e5a8]"}`}>{(q.microstructure.vpinToxicity * 100).toFixed(1)}% ({q.microstructure.vpinRegime})</b>
                  </div>
                </div>
              </div>

              <div className="grid grid-cols-1 lg:grid-cols-2 gap-2.5 text-[10.5px] font-mono">
                {/* Double-Barrier Candidate Evaluator */}
                <div className="p-2 rounded-xl bg-[#060913]/80 border border-sky-400/[0.14] space-y-1.5">
                  <div className="flex items-center justify-between">
                    <span className="font-sans font-bold text-[#eef4ff] text-[11px]">Double-Barrier First-Passage & 4-Bar Bootstrap</span>
                    <span className="text-[9.5px] text-cyan-300">Pref: {q.candidates.preferredSide?.toUpperCase() || "--"}</span>
                  </div>
                  {[q.candidates.long, q.candidates.short].map((c) => {
                    if (!c?.ok) return null;
                    const isLong = c.side === "long";
                    return (
                      <div key={c.side} className={`p-1.5 rounded-lg border ${
                        c.verdict === "PASS"
                          ? "bg-[#00e5a8]/[0.06] border-[#00e5a8]/35"
                          : c.verdict === "CONDITIONAL"
                          ? "bg-amber-400/[0.06] border-amber-400/35"
                          : "bg-white/[0.02] border-white/[0.08]"
                      }`}>
                        <div className="flex items-center justify-between">
                          <span className={`font-bold ${isLong ? "text-[#00e5a8]" : "text-[#ff8aa6]"}`}>
                            {c.side.toUpperCase()} · Entry {fmtPx(c.entry, pxStep, q.priceDecimals ?? pxDec)} | SL {fmtPx(c.sl, pxStep, q.priceDecimals ?? pxDec)} | TP {fmtPx(c.tp, pxStep, q.priceDecimals ?? pxDec)}
                          </span>
                          <span className={`px-1.5 py-[1px] rounded text-[9px] font-bold ${
                            c.verdict === "PASS" ? "bg-[#00e5a8]/20 text-[#00e5a8]" : c.verdict === "CONDITIONAL" ? "bg-amber-400/20 text-amber-200" : "bg-rose-500/20 text-rose-200"
                          }`}>
                            {c.verdict} · effR {c.effR.toFixed(2)}
                          </span>
                        </div>
                        <div className="flex items-center justify-between text-[9.5px] text-[#9db0d1] mt-0.5">
                          <span>P_fill(8h/24h): {(c.pFill8h * 100).toFixed(1)}% / {(c.pFill24h * 100).toFixed(1)}%</span>
                          <span>P_win Blend/Boot: {(c.pWinBlend * 100).toFixed(1)}% / {(c.pWinBootstrap * 100).toFixed(1)}%</span>
                          <span className={c.evR > 0 ? "text-[#00e5a8] font-bold" : "text-[#ff8aa6]"}>EV {c.evR >= 0 ? "+" : ""}{c.evR.toFixed(2)}R</span>
                        </div>
                        {c.failReasons?.length > 0 && (
                          <div className="text-[9px] text-amber-300/90 mt-0.5 truncate">Flags: {c.failReasons.join(" · ")}</div>
                        )}
                      </div>
                    );
                  })}
                </div>

                {/* Macro, Carry, COT & Sizing */}
                <div className="p-2 rounded-xl bg-[#060913]/80 border border-sky-400/[0.14] space-y-1.5">
                  <div className="font-sans font-bold text-[#eef4ff] text-[11px]">
                    {q.fxMacro?.supported ? "FX Policy Carry, COT & Rolling Macro Betas" : "Rolling Macro Betas & Half-Kelly / CVaR Sizing"}
                  </div>
                  <div className="grid grid-cols-2 gap-x-3 gap-y-0.5 text-[10px]">
                    <span className="text-[#64789c]">Betas (DXY / 10Y / VIX)</span>
                    <b className="text-right text-[#eef4ff]">
                      {q.fxMacro?.betas?.betaDxy != null ? q.fxMacro.betas.betaDxy.toFixed(2) : "N/A"} /{" "}
                      {q.fxMacro?.betas?.betaUs10y != null ? q.fxMacro.betas.betaUs10y.toFixed(2) : "N/A"} /{" "}
                      {q.fxMacro?.betas?.betaVix != null ? q.fxMacro.betas.betaVix.toFixed(2) : "N/A"}
                    </b>
                    {q.fxMacro?.supported && (
                      <>
                        <span className="text-[#64789c]">BIS Rates (B / Q / Diff)</span>
                        <b className="text-right text-cyan-300">
                          {q.fxMacro.policyRateBasePct ?? "--"}% / {q.fxMacro.policyRateQuotePct ?? "--"}% ({q.fxMacro.policyDiffPct != null ? `${q.fxMacro.policyDiffPct >= 0 ? "+" : ""}${q.fxMacro.policyDiffPct.toFixed(2)}%` : "--"})
                        </b>
                        <span className="text-[#64789c]">Carry-to-Vol / MT5 Swaps</span>
                        <b className="text-right text-[#eef4ff]">
                          {q.fxMacro.carryToVol != null ? q.fxMacro.carryToVol.toFixed(2) : "N/A"} · L {q.fxMacro.mt5SwapLong ?? "--"} / S {q.fxMacro.mt5SwapShort ?? "--"}
                        </b>
                        <span className="text-[#64789c]">CME Basis / Tri-Arb</span>
                        <b className="text-right text-[#eef4ff]">
                          {q.fxMacro.cmeBasisBps != null ? `${q.fxMacro.cmeBasisBps.toFixed(2)} bps` : "N/A"} / {q.fxMacro.triArbResidualBps != null ? `${q.fxMacro.triArbResidualBps.toFixed(2)} bps` : "N/A"}
                        </b>
                        <span className="text-[#64789c]">CFTC COT ({q.fxMacro.cot?.asOf || "N/A"})</span>
                        <b className="text-right text-amber-300">
                          {q.fxMacro.cot?.levFundsZ3y != null ? `LevZ3y ${q.fxMacro.cot.levFundsZ3y.toFixed(2)}` : q.fxMacro.cot?.noncommZ3y != null ? `NCZ3y ${q.fxMacro.cot.noncommZ3y.toFixed(2)}` : "N/A"}
                          {q.fxMacro.cot?.assetMgrZ3y != null ? ` · AM ${q.fxMacro.cot.assetMgrZ3y.toFixed(2)}` : ""}
                        </b>
                      </>
                    )}
                    <span className="text-[#64789c]">VaR95 / CVaR99 (1-bar)</span>
                    <b className="text-right text-[#ff8aa6]">{q.sizing.var95BarPct.toFixed(3)}% / {q.sizing.cvar99BarPct.toFixed(3)}%</b>
                    <span className="text-[#64789c]">Half-Kelly / Risk Budget</span>
                    <b className="text-right text-[#00e5a8]">
                      {q.sizing.halfKellyPct.toFixed(2)}% · ${q.sizing.recommendedRiskUsd.toFixed(2)} (Cap ${q.sizing.bookCapUsd.toFixed(2)})
                    </b>
                  </div>
                </div>
              </div>
            </>
          )}
        </div>

        {/* TAB 5: ML LIVE ENGINE & SQLITE BLOTTER (id="liveEnginePanel" always mounted) */}
        <div
          id="liveEnginePanel"
          className={`${s.studioTab === "live" ? "flex" : "hidden"} flex-col flex-1 min-h-0 overflow-y-auto p-3 gap-3`}
        >
          <div className="flex items-center justify-between flex-wrap gap-2">
            <div className="flex items-center gap-2 flex-wrap font-mono text-[11px]">
              <span className={`px-2 py-1 rounded-lg border font-bold ${
                le.execution_enabled
                  ? "bg-[#00e5a8]/15 text-[#00e5a8] border-[#00e5a8]/35"
                  : "bg-amber-400/15 text-amber-300 border-amber-400/35"
              }`}>
                {le.execution_enabled ? "LIVE EXECUTION ON" : "DRY RUN - LOG ONLY"}
              </span>
              <span className="px-2 py-1 rounded-lg bg-[#0f172a] border border-sky-400/[0.14]">
                Equity: <strong>{fmtUsd(le.equity_usd || 0)}</strong>
              </span>
              <span className="px-2 py-1 rounded-lg bg-[#0f172a] border border-sky-400/[0.14]">
                Book Risk: <strong>{fmtUsd(le.book_risk_usd || 0)}</strong> / {fmtUsd(le.max_book_risk_usd || 12.5)}
              </span>
              <span className="px-2 py-1 rounded-lg bg-[#0f172a] border border-sky-400/[0.14]">
                Live PnL: <strong className={Number(pnl.live_total_pnl_usd || 0) >= 0 ? "text-[#00e5a8]" : "text-[#ff3b6b]"}>
                  {Number(pnl.live_total_pnl_usd || 0) >= 0 ? "+" : ""}{fmtUsd(pnl.live_total_pnl_usd || 0)}
                </strong>
              </span>
              <span className="px-2 py-1 rounded-lg bg-[#0f172a] border border-sky-400/[0.14]">
                Dry PnL: <strong className={Number(pnl.dry_total_pnl_usd || 0) >= 0 ? "text-[#00e5a8]" : "text-[#ff3b6b]"}>
                  {Number(pnl.dry_total_pnl_usd || 0) >= 0 ? "+" : ""}{fmtUsd(pnl.dry_total_pnl_usd || 0)}
                </strong>
              </span>
            </div>

            <div className="flex items-center gap-1.5">
              {(["ALL", "LIVE", "DRY"] as const).map((m) => (
                <button
                  key={m}
                  onClick={() => s.setFilterState({ liveTradeModeFilter: m })}
                  className={`px-2 py-1 rounded text-[10px] font-bold ${
                    s.liveTradeModeFilter === m ? "bg-sky-500 text-white" : "bg-white/[0.05] text-[#9db0d1]"
                  }`}
                >
                  {m}
                </button>
              ))}
              <button
                onClick={toggleExecutionSwitch}
                className="px-2.5 py-1 rounded bg-white/[0.06] hover:bg-white/10 text-[10px] font-bold text-[#eef4ff] border border-sky-400/25"
              >
                Toggle Switch
              </button>
              <button
                onClick={() => loadLiveEngine()}
                className="p-1 rounded bg-white/[0.06] hover:bg-white/10 text-[#9db0d1]"
              >
                <RefreshCw className="w-3.5 h-3.5" />
              </button>
            </div>
          </div>

          <div className="grid grid-cols-1 lg:grid-cols-2 gap-3 text-[10.5px] font-mono">
            <div className="p-2 rounded-xl bg-[#060913]/75 border border-sky-400/[0.12] space-y-1">
              <div className="font-sans font-bold text-[#eef4ff] mb-1">
                Active Engine Setups ({(le.active_setups || []).length}) & Open MT5 ({(le.open_positions || []).length})
              </div>
              {(le.active_setups || []).length === 0 && (le.open_positions || []).length === 0 ? (
                <div className="text-[#64789c] font-sans">No active setups right now.</div>
              ) : (
                <>
                  {(le.active_setups || []).map((st: any, i: number) => (
                    <div
                      key={i}
                      onClick={() => { if (st.sym) { s.setSym(st.sym); } }}
                      className="flex items-center justify-between px-2 py-1 rounded bg-[#0f172a] hover:bg-sky-500/15 cursor-pointer"
                    >
                      <span><strong>{st.sym}</strong> {st.side} · {st.setup_name || st.model}</span>
                      <span className="text-[#00e5a8]">@{fmtPx(st.entry_px || 0)} · R {Number(st.rr || 0).toFixed(2)}</span>
                    </div>
                  ))}
                  {(le.open_positions || []).map((p: any, i: number) => (
                    <div key={`mt5-${i}`} className="flex items-center justify-between px-2 py-1 rounded bg-[#0f172a]/70">
                      <span>MT5 <strong>{p.symbol}</strong> {p.side} {p.volume}</span>
                      <span className={Number(p.profit || 0) >= 0 ? "text-[#00e5a8]" : "text-[#ff3b6b]"}>
                        {fmtUsd(p.profit || 0)}
                      </span>
                    </div>
                  ))}
                </>
              )}
            </div>

            <div className="p-2 rounded-xl bg-[#060913]/75 border border-sky-400/[0.12] space-y-1 max-h-[145px] overflow-y-auto">
              <div className="font-sans font-bold text-[#eef4ff] mb-1">
                SQLite Trade Blotter ({dbTrades.length})
              </div>
              {dbTrades.slice(0, 12).map((tr: any, i: number) => (
                <div key={i} className="flex items-center justify-between px-2 py-1 rounded bg-[#0f172a]/70">
                  <span>
                    <strong className="text-sky-300">{tr.mode}</strong> · {tr.sym} {tr.side} @{fmtPx(tr.entry_px || 0)}
                  </span>
                  <span className={Number(tr.pnl_usd || 0) >= 0 ? "text-[#00e5a8]" : "text-[#ff3b6b]"}>
                    {tr.status} ({fmtUsd(tr.pnl_usd || 0)})
                  </span>
                </div>
              ))}
            </div>
          </div>
        </div>
      </motion.section>
    </AnimatePresence>
  );
});
