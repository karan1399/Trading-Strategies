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
import { motion, useIsPresent, useReducedMotion } from "framer-motion";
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
import { StrategyPerformancePanel } from "./StrategyPerformancePanel";
import { loadAll, loadLiveEngine, loadQuantTelemetry, runDryEngineAction, toggleExecutionSwitch } from "../services/wsManager";
import { useTerminalStore } from "../store/terminalStore";
import { ALL_Z2_SYMS, FpSignal, IcebergOrderEvent, isFxSym, SignalStudyMetric, WallRow } from "../types/terminal";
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
  const reducedMotion = useReducedMotion();
  const isPresent = useIsPresent();
  const s = useTerminalStore(useShallow((state) => ({
    activeTierTf: state.activeTierTf, clearLevelHighlights: state.clearLevelHighlights, conf: state.conf, data: state.data, drawerOpen: state.drawerOpen,
    drawerTall: state.drawerTall, enabledSigTypes: state.enabledSigTypes, focusIcebergLevel: state.focusIcebergLevel, gexData: state.gexData, iceEvents: state.iceEvents,
    iceStatusFilter: state.iceStatusFilter, iceThreshUsd: state.iceThreshUsd, iceVenue: state.iceVenue, liveEngine: state.liveEngine,
    liveTradeModeFilter: state.liveTradeModeFilter, pinLevel: state.pinLevel, quantData: state.quantData, quantLoading: state.quantLoading,
    selectedConfKey: state.selectedConfKey, setDrawer: state.setDrawer, setDrawerTall: state.setDrawerTall, setFilterState: state.setFilterState,
    setSym: state.setSym, setTf: state.setTf, setUnifiedThreshold: state.setUnifiedThreshold, showLadderPreview: state.showLadderPreview, sigData: state.sigData, sigFilter: state.sigFilter,
    sigSearch: state.sigSearch, studioTab: state.studioTab, sym: state.sym, tf: state.tf, toggleSigType: state.toggleSigType,
    wallFilter: state.wallFilter, wallSearch: state.wallSearch,
  })));

  const [liveSubTab, setLiveSubTab] = useState<"overview" | "scanner" | "blotter" | "sl_audit" | "logs">("overview");
  const [slAuditFilter, setSlAuditFilter] = useState<"ALL" | "GUARDED" | "QUARANTINED" | "CD12H" | "MAXZ" | "HEALTHY">("ALL");
  const [slAuditSearch, setSlAuditSearch] = useState("");
  const [blotterStatusFilter, setBlotterStatusFilter] = useState<"ALL" | "OPEN" | "CLOSED">("ALL");
  const [blotterSearch, setBlotterSearch] = useState("");
  const [scannerStatusFilter, setScannerStatusFilter] = useState<"ALL" | "READY" | "ML_FILTERED" | "EXCLUDED" | "NO_WALL">("ALL");
  const [scannerSearch, setScannerSearch] = useState("");
  const [logLevelFilter, setLogLevelFilter] = useState<"ALL" | "TRADE" | "WARN" | "ERROR" | "INFO">("ALL");
  const [logEventFilter, setLogEventFilter] = useState<string>("ALL");
  const [logSearch, setLogSearch] = useState("");
  const [expandedLogId, setExpandedLogId] = useState<number | null>(null);
  const [dryBusy, setDryBusy] = useState<string | null>(null);
  const [dryMsg, setDryMsg] = useState<{ ok: boolean; text: string } | null>(null);
  const [editingPaperEq, setEditingPaperEq] = useState(false);
  const [paperEqDraft, setPaperEqDraft] = useState("10000");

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
    const rows: any[] = (le.db_trades || []).filter((r: any) => String(r.status || "") !== "DRY_ARCHIVED");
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

  const readySetups = useMemo(
    () =>
      (le.active_setups || [])
        .filter((st: any) => st.status === "READY_SETUP" || st.status === "SHADOW_OBSERVE")
        .slice()
        .sort(
          (a: any, b: any) =>
            Number(Boolean(b.ml_pass)) - Number(Boolean(a.ml_pass)) ||
            Number(b.expected_r ?? b.ml_prob ?? 0) - Number(a.expected_r ?? a.ml_prob ?? 0),
        ),
    [le.active_setups],
  );
  const mlPassSetups = useMemo(
    () => readySetups.filter((st: any) => st.ml_pass === true),
    [readySetups],
  );
  const activeDryTrades = useMemo(
    () => (le.db_trades || []).filter((t: any) => t.mode === "DRY" && (t.status === "DRY_OPEN" || t.status === "DRY_PENDING")),
    [le.db_trades],
  );
  const actionableEngineCount = mlPassSetups.length + activeDryTrades.length + (le.open_positions || []).length;

  const filteredBlotterTrades = useMemo(() => {
    return dbTrades.filter((tr: any) => {
      const st = String(tr.status || "");
      const isOpen = st === "DRY_OPEN" || st === "DRY_PENDING" || st === "LIVE_OPEN" || st === "LIVE_PENDING";
      if (blotterStatusFilter === "OPEN" && !isOpen) return false;
      if (blotterStatusFilter === "CLOSED" && isOpen) return false;
      if (blotterSearch.trim()) {
        const qStr = blotterSearch.trim().toLowerCase();
        return (
          String(tr.sym || "").toLowerCase().includes(qStr) ||
          String(tr.setup_type || "").toLowerCase().includes(qStr) ||
          st.toLowerCase().includes(qStr) ||
          String(tr.exit_reason || "").toLowerCase().includes(qStr)
        );
      }
      return true;
    });
  }, [dbTrades, blotterStatusFilter, blotterSearch]);

  const filteredScannerSlots = useMemo(() => {
    const slots: any[] = le.active_setups || [];
    return slots.filter((sl) => {
      const st = String(sl.status || "");
      if (scannerStatusFilter === "READY" && !(st === "READY_SETUP" && sl.ml_pass === true)) return false;
      if (scannerStatusFilter === "ML_FILTERED" && !(st === "READY_SETUP" && sl.ml_pass === false)) return false;
      if (scannerStatusFilter === "EXCLUDED" && st !== "PROFILE_EXCLUDED") return false;
      if (scannerStatusFilter === "NO_WALL" && st !== "NO_WALL_MATCH") return false;
      if (scannerSearch.trim()) {
        const qStr = scannerSearch.trim().toLowerCase();
        return (
          String(sl.sym || "").toLowerCase().includes(qStr) ||
          String(sl.tf || "").toLowerCase().includes(qStr) ||
          String(sl.setup_type || "").toLowerCase().includes(qStr) ||
          st.toLowerCase().includes(qStr)
        );
      }
      return true;
    });
  }, [le.active_setups, scannerStatusFilter, scannerSearch]);

  const filteredLogs = useMemo(() => {
    const logs: any[] = le.trading_logs || [];
    return logs.filter((lg) => {
      if (s.liveTradeModeFilter !== "ALL" && String(lg.mode || "").toUpperCase() !== s.liveTradeModeFilter && lg.mode !== "SYSTEM") return false;
      if (logLevelFilter !== "ALL" && String(lg.level || "").toUpperCase() !== logLevelFilter) return false;
      if (logEventFilter !== "ALL" && String(lg.event_type || "").toUpperCase() !== logEventFilter) return false;
      if (logSearch.trim()) {
        const qStr = logSearch.trim().toLowerCase();
        return (
          String(lg.message || "").toLowerCase().includes(qStr) ||
          String(lg.sym || "").toLowerCase().includes(qStr) ||
          String(lg.event_type || "").toLowerCase().includes(qStr) ||
          String(lg.setup_type || "").toLowerCase().includes(qStr)
        );
      }
      return true;
    });
  }, [le.trading_logs, s.liveTradeModeFilter, logLevelFilter, logEventFilter, logSearch]);

  const execDryAction = async (label: string, payload: Record<string, any>) => {
    setDryBusy(label);
    setDryMsg(null);
    try {
      const res = await runDryEngineAction(payload);
      if (payload.action === "replay_sim" && res?.replay_result) {
        const rr = res.replay_result;
        setDryMsg({ ok: true, text: `Replayed ${rr.days}d: ${rr.staged} paper trades staged, ${rr.closed_events} exits resolved` });
      } else if (payload.action === "scan") {
        const ss = res?.scan_summary || {};
        setDryMsg({ ok: true, text: `Scanned ${ss.total_slots ?? 39} slots (${ss.symbols_scanned ?? 21} syms) in ${Math.round(Number(ss.scan_ms || 0))}ms · ${ss.ml_pass_setups ?? 0} ML-ready` });
      } else {
        setDryMsg({ ok: true, text: `${label} completed` });
      }
    } catch (err: any) {
      setDryMsg({ ok: false, text: String(err?.message || err) });
    } finally {
      setDryBusy(null);
    }
  };

  const exportBlotterCsv = () => {
    const hdr = ["id", "mode", "status", "sym", "tf", "side", "setup_type", "entry_price", "sl_price", "trail_sl", "tp_price", "exit_price", "risk_usd", "realized_pnl_usd", "unrealized_pnl_usd", "realized_r", "max_r", "mae_r", "trail_phase", "exit_reason", "opened_ts", "closed_ts"];
    const lines = [hdr.join(",")];
    for (const tr of filteredBlotterTrades) {
      lines.push(hdr.map((k) => JSON.stringify(tr[k] ?? "")).join(","));
    }
    const blob = new Blob([lines.join("\n")], { type: "text/csv" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = `trade_blotter_${s.liveTradeModeFilter.toLowerCase()}.csv`;
    a.click();
  };

  const exportLogsJson = () => {
    const blob = new Blob([JSON.stringify(filteredLogs, null, 2)], { type: "application/json" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = `engine_audit_logs_${Date.now()}.json`;
    a.click();
  };

  const fmtTsShort = (tsSec?: number | null) => {
    if (!tsSec || !Number.isFinite(tsSec) || tsSec <= 0) return "--";
    return new Date(Number(tsSec) * 1000).toISOString().slice(5, 16).replace("T", " ");
  };

  const jumpSymTf = (rawSym?: string, rawTf?: string) => {
    if (!rawSym) return;
    const cleanSym = String(rawSym).toUpperCase().replace(/USDT$/, "");
    if (cleanSym && s.sym !== cleanSym) s.setSym(cleanSym);
    if (rawTf) {
      const cleanTf = String(rawTf).toLowerCase();
      if (["15m", "1h", "4h", "1d"].includes(cleanTf) && s.tf !== cleanTf) s.setTf(cleanTf);
    }
  };

  return (
      <motion.section
        inert={!isPresent || !s.drawerOpen}
        aria-hidden={!isPresent || !s.drawerOpen}
        aria-label="Analytics workspace"
        initial={reducedMotion ? false : { height: 0, opacity: 0 }}
        animate={{ height: s.drawerTall ? 430 : 272, opacity: 1 }}
        exit={{ height: 0, opacity: 0 }}
        transition={{ duration: reducedMotion ? 0 : 0.18, ease: "easeOut" }}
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
              ["live", `ML Live Engine (${actionableEngineCount})`],
              ["strats", "Strategy Lab"],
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
            <div className="flex items-center gap-2 flex-wrap">
              <div className="flex items-center gap-1">
                {["all", "buy", "sell", "fin", "abs", "trap", "exh", "div", "sdiv"].map((f) => (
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
              <div className="hidden md:flex items-center gap-1 pl-2 border-l border-sky-400/[0.15]" title="Toggle signal overlays directly on candles">
                <span className="text-[9.5px] font-semibold uppercase tracking-wide text-[#64789c] mr-0.5">Chart:</span>
                {([
                  ["exh", "Exh"], ["trap", "Trap"], ["abs", "Abs"], ["div", "Div"], ["sdiv", "SDiv"], ["fin", "0x"],
                ] as const).map(([key, lbl]) => {
                  const on = s.enabledSigTypes.includes(key);
                  return (
                    <button
                      key={key}
                      onClick={() => s.toggleSigType(key)}
                      className={`px-1.5 py-0.5 rounded text-[9.5px] font-bold border transition ${
                        on
                          ? "bg-violet-500/25 text-violet-200 border-violet-400/55"
                          : "bg-white/[0.02] text-[#64789c] border-white/[0.06] hover:text-[#cbd5e1]"
                      }`}
                    >
                      {lbl}
                    </button>
                  );
                })}
              </div>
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
          {filteredIceEvents.length === 0 && s.iceEvents.length > 0 && (
            <div className="flex items-center justify-between px-3 py-1.5 bg-amber-500/10 border-b border-amber-400/25 text-[10.5px] text-amber-200 shrink-0">
              <span>
                0 icebergs ≥ {fmtUsd(s.iceThreshUsd)} on {s.sym}, but <strong>{s.iceEvents.length}</strong> smaller iceberg episodes were detected below your current threshold.
              </span>
              <button
                onClick={() => s.setUnifiedThreshold(5000, "ice")}
                className="px-2 py-0.5 rounded bg-amber-400/20 hover:bg-amber-400/30 border border-amber-300/40 font-bold text-amber-100"
              >
                Show ≥ $5K
              </button>
            </div>
          )}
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

        {/* TAB 5: ML LIVE ENGINE & DRY-RUN DESK (id="liveEnginePanel" always mounted) */}
        <div
          id="liveEnginePanel"
          className={`${s.studioTab === "live" ? "flex" : "hidden"} flex-col flex-1 min-h-0 overflow-hidden`}
        >
          {/* Top Telemetry & Action Ribbon */}
          <div className="flex items-center justify-between flex-wrap gap-1.5 px-3 py-1.5 bg-[#060913]/65 border-b border-sky-400/[0.12] shrink-0">
            <div className="flex items-center gap-1.5 flex-wrap font-mono text-[10.5px]">
              <span className={`px-2 py-0.5 rounded-md border font-bold ${
                le.execution_enabled
                  ? "bg-[#00e5a8]/15 text-[#00e5a8] border-[#00e5a8]/35"
                  : "bg-amber-400/15 text-amber-300 border-amber-400/35"
              }`}>
                {le.execution_enabled ? "LIVE EXECUTION ON" : "DRY RUN · PAPER DESK"}
              </span>

              {editingPaperEq ? (
                <form
                  onSubmit={(e) => {
                    e.preventDefault();
                    const v = Number(paperEqDraft);
                    if (Number.isFinite(v) && v >= 500) {
                      void execDryAction("Paper equity update", { action: "set_paper_equity", paper_equity_usd: v });
                    }
                    setEditingPaperEq(false);
                  }}
                  className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded bg-[#0f172a] border border-sky-400/35"
                >
                  <span className="text-[#9db0d1] text-[9.5px]">Paper $</span>
                  <input
                    type="number"
                    min={500}
                    max={1000000}
                    step={100}
                    value={paperEqDraft}
                    onChange={(e) => setPaperEqDraft(e.target.value)}
                    className="w-20 bg-transparent text-[#eef4ff] text-[10.5px] focus:outline-none"
                    autoFocus
                  />
                  <button type="submit" className="px-1.5 py-0.2 rounded bg-sky-500 text-white text-[9.5px] font-bold">Save</button>
                  <button type="button" onClick={() => setEditingPaperEq(false)} className="text-[#64789c] hover:text-white text-[9.5px]">✕</button>
                </form>
              ) : (
                <button
                  type="button"
                  onClick={() => {
                    setPaperEqDraft(String(Math.round(Number(le.paper_equity_usd || 10000))));
                    setEditingPaperEq(true);
                  }}
                  title="Click to configure Paper Equity base"
                  className="px-2 py-0.5 rounded-md bg-[#0f172a] hover:bg-sky-500/15 border border-sky-400/[0.16] text-left"
                >
                  Paper Eq: <strong className="text-sky-200">{fmtUsd(Number(le.paper_net_equity_usd ?? le.paper_equity_usd ?? 10000))}</strong>
                  <span className="text-[#64789c] ml-1">(Base {fmtUsd(Number(le.paper_equity_usd ?? 10000))})</span>
                </button>
              )}

              <span className="px-2 py-0.5 rounded-md bg-[#0f172a] border border-sky-400/[0.14]">
                {le.equity_verified ? (
                  <>
                    MT5 Eq: <strong className="text-[#00e5a8]">{fmtUsd(Number(le.equity_usd || 0))}</strong>
                    <span className="text-[#9db0d1] ml-1">
                      · Bal {fmtUsd(Number(pnl.mt5_balance_usd ?? le.mt5_status?.balance ?? 0))}
                      {" "}· Pos {Number((le.open_positions || []).length)}{Number(le.max_open_positions ?? 4) > 0 ? `/${Number(le.max_open_positions ?? 4)}` : " (No Cap)"} · Risk/Tr ${Number(le.min_trade_risk_usd ?? 15)}–${Number(le.per_trade_risk_usd ?? 20)}{le.allow_min_lot_fallback !== false ? ` (else 0.01 <= $${Number(le.min_lot_max_risk_usd ?? 45)})` : ""} · Spread Gate ON
                    </span>
                  </>
                ) : (
                  <>Paper Risk: <strong className="text-amber-300">{fmtUsd(Number(le.dry_book_risk_usd || 0))}</strong> / {fmtUsd(Number(le.max_book_risk_usd || 300))}</>
                )}
              </span>

              <span className="px-2 py-0.5 rounded-md bg-[#0f172a] border border-sky-400/[0.14]">
                Dry PnL:{" "}
                <strong className={Number(pnl.dry_total_pnl_usd || 0) >= 0 ? "text-[#00e5a8]" : "text-[#ff3b6b]"}>
                  {Number(pnl.dry_total_pnl_usd || 0) >= 0 ? "+" : ""}{fmtUsd(Number(pnl.dry_total_pnl_usd || 0))}
                </strong>
                <span className="text-[#64789c] ml-1">
                  ({pnl.dry_wins ?? 0}W/{pnl.dry_losses ?? 0}L · WR {Number(pnl.dry_wr_pct || 0).toFixed(0)}% · PF {Number(pnl.dry_pf || 0).toFixed(2)})
                </span>
              </span>

              <span className="px-2 py-0.5 rounded-md bg-[#0f172a] border border-sky-400/[0.14]" title={`MT5 Account Realized Closed: ${Number(pnl.mt5_closed_pnl_usd || 0) >= 0 ? "+" : ""}${fmtUsd(Number(pnl.mt5_closed_pnl_usd || 0))} · Auto Engine Book: ${Number(pnl.live_total_pnl_usd || 0) >= 0 ? "+" : ""}${fmtUsd(Number(pnl.live_total_pnl_usd || 0))}`}>
                MT5 Float:{" "}
                <strong className={Number(pnl.mt5_floating_pnl_usd ?? le.mt5_open_floating_usd ?? 0) >= 0 ? "text-[#00e5a8]" : "text-[#ff3b6b]"}>
                  {Number(pnl.mt5_floating_pnl_usd ?? le.mt5_open_floating_usd ?? 0) >= 0 ? "+" : ""}{fmtUsd(Number(pnl.mt5_floating_pnl_usd ?? le.mt5_open_floating_usd ?? 0))}
                </strong>
                <span className="text-[#9db0d1] ml-1">
                  · Closed <strong className={Number(pnl.mt5_closed_pnl_usd || 0) >= 0 ? "text-[#00e5a8]" : "text-[#ff3b6b]"}>{Number(pnl.mt5_closed_pnl_usd || 0) >= 0 ? "+" : ""}{fmtUsd(Number(pnl.mt5_closed_pnl_usd || 0))}</strong>
                  {" "}· Auto <strong className={Number(pnl.live_total_pnl_usd || 0) >= 0 ? "text-cyan-300" : "text-[#ff8aa6]"}>{Number(pnl.live_total_pnl_usd || 0) >= 0 ? "+" : ""}{fmtUsd(Number(pnl.live_total_pnl_usd || 0))}</strong>
                </span>
              </span>
            </div>

            <div className="flex items-center gap-1 flex-wrap">
              <span className="px-2 py-0.5 rounded bg-sky-500/15 border border-sky-400/30 text-[10px] font-mono font-bold text-sky-200">
                Strategy: {le.strategy_profile || `30M_DUAL_Z2_SQZ (All ${ALL_Z2_SYMS.length} Assets L+S · 4H E233 · PM288 Day-VWAP · Z2 2.25A + SQZ 1.75A / 5.0R · STEP3)`}
              </span>
              {(["ALL", "LIVE", "DRY"] as const).map((m) => (
                <button
                  key={m}
                  onClick={() => s.setFilterState({ liveTradeModeFilter: m })}
                  className={`px-1.5 py-0.5 rounded text-[10px] font-bold ${
                    s.liveTradeModeFilter === m ? "bg-sky-500 text-white" : "bg-white/[0.05] text-[#9db0d1]"
                  }`}
                >
                  {m}
                </button>
              ))}
              {le.execution_control_available !== false && (
                <button
                  onClick={() => void toggleExecutionSwitch()}
                  className="px-2 py-0.5 rounded bg-white/[0.06] hover:bg-white/10 text-[10px] font-bold text-[#eef4ff] border border-sky-400/25"
                >
                  Toggle Switch
                </button>
              )}
              <button
                onClick={() => void loadLiveEngine()}
                className="p-1 rounded bg-white/[0.06] hover:bg-white/10 text-[#9db0d1]"
                title="Refresh Live Engine snapshot"
              >
                <RefreshCw className="w-3 h-3" />
              </button>
            </div>
          </div>

          {/* Sub-Navigation Bar */}
          <div className="flex items-center justify-between gap-2 px-3 py-1 bg-[#0a101d]/90 border-b border-sky-400/[0.10] shrink-0 flex-wrap">
            <div className="flex items-center gap-1">
              {([
                ["overview", `Active Book & Ready (${actionableEngineCount})`],
                ["scanner", `Universe Matrix (${(le.active_setups || []).length})`],
                ["blotter", `SQLite Blotter (${dbTrades.length})`],
                ["sl_audit", `Per-Asset SL Audit (${(le.asset_sl_audit?.assets || []).length})`],
                ["logs", `Execution & Dry Logs (${(le.trading_logs || []).length})`],
              ] as const).map(([tid, tlabel]) => (
                <button
                  key={tid}
                  type="button"
                  onClick={() => setLiveSubTab(tid)}
                  className={`px-2 py-0.5 rounded text-[10.5px] font-semibold transition ${
                    liveSubTab === tid
                      ? "bg-sky-500/25 text-sky-200 border border-sky-400/40"
                      : "text-[#9db0d1] hover:text-[#eef4ff] hover:bg-white/[0.04]"
                  }`}
                >
                  {tlabel}
                </button>
              ))}
            </div>
            <div className="flex items-center gap-2 text-[10px] font-mono text-[#9db0d1]">
              {dryMsg && (
                <span className={dryMsg.ok ? "text-emerald-300" : "text-rose-300"}>
                  {dryMsg.text}
                </span>
              )}
              {le.scan_summary?.latest_bar_close_utc && (
                <span className="text-[#64789c]">
                  Bar {String(le.scan_summary.latest_bar_close_utc).slice(5, 16).replace("T", " ")} UTC · {le.scan_summary.insufficient_bars ?? 0} missing
                </span>
              )}
            </div>
          </div>

          {/* SUB-TAB 1: OVERVIEW & READY SETUPS */}
          {liveSubTab === "overview" && (
            <div className="grid grid-cols-1 lg:grid-cols-2 gap-2.5 p-2.5 overflow-y-auto flex-1 min-h-0 text-[10.5px] font-mono">
              {/* Left Column: Ready Setups + Open Paper/MT5 Positions */}
              <div className="flex flex-col gap-2">
                <div className="p-2 rounded-xl bg-[#060913]/80 border border-sky-400/[0.14] space-y-1.5">
                  <div className="flex items-center justify-between">
                    <span className="font-sans font-bold text-[#eef4ff] text-[11px]">
                      Actionable ML Setups ({mlPassSetups.length} pass / {readySetups.length} cand)
                    </span>
                    <span className="text-[9.5px] text-[#64789c]">
                      {le.scan_summary?.total_slots ?? (le.active_setups || []).length} slots · {le.scan_summary?.symbols_scanned ?? 21} syms
                    </span>
                  </div>
                  {readySetups.length === 0 ? (
                    <div className="py-2 text-[#9db0d1] font-sans text-[10.5px] flex items-center justify-between gap-2 flex-wrap">
                      <span>
                        0 setups firing on current closed candle ({le.scan_summary?.no_wall_match ?? 0} no-wall · {le.scan_summary?.profile_excluded ?? 0} profile-gated).
                      </span>
                      {(le.scan_summary?.profile_excluded ?? 0) > 0 && (
                        <button
                          type="button"
                          onClick={() => void execDryAction("Switch ALL_V3", { action: "scan", profile: "ALL_V3" })}
                          className="px-2 py-0.5 rounded bg-sky-500/20 hover:bg-sky-500/30 border border-sky-400/35 text-sky-200 font-bold text-[10px]"
                        >
                          Unlock {le.scan_summary.profile_excluded} ALL_V3 Candidates
                        </button>
                      )}
                    </div>
                  ) : (
                    <div className="space-y-1 max-h-[135px] overflow-y-auto pr-1">
                      {readySetups.map((st: any, idx: number) => {
                        const isLong = String(st.side || st.regime || "").toLowerCase() === "long";
                        const erVal = Number(st.expected_r ?? st.ml_prob ?? 0);
                        const thrVal = Number(st.er_thr ?? st.ml_thr ?? 0);
                        return (
                          <div
                            key={`${st.sym}-${st.tf}-${st.setup_type}-${idx}`}
                            onClick={() => jumpSymTf(st.sym, st.tf)}
                            className="flex items-center justify-between gap-2 px-2 py-1 rounded bg-[#0f172a] hover:bg-sky-500/15 cursor-pointer border border-white/[0.05]"
                          >
                            <div className="truncate">
                              <strong className="text-[#eef4ff]">{st.sym}</strong>{" "}
                              <span className="text-sky-300">{st.tf}</span>{" "}
                              <span className={isLong ? "text-[#00e5a8] font-bold" : "text-[#ff8aa6] font-bold"}>
                                {String(st.side || "").toUpperCase()}
                              </span>{" "}
                              <span className="text-[#9db0d1]">{st.setup_type}</span>
                            </div>
                            <div className="flex items-center gap-1.5 shrink-0">
                              <span className="text-[#eef4ff]">@{fmtPx(Number(st.entry || 0))}</span>
                              <span className="text-[#ff8aa6]">SL {fmtPx(Number(st.sl || 0))}</span>
                              <span className="text-[#00e5a8]">TP {fmtPx(Number(st.tp || 0))}</span>
                              <span className={`px-1 py-0.2 rounded text-[9.5px] ${st.ml_pass ? "bg-emerald-500/20 text-emerald-200" : "bg-amber-500/15 text-amber-300"}`}>
                                E[R] {erVal >= 0 ? "+" : ""}{erVal.toFixed(2)}/{thrVal.toFixed(2)}
                              </span>
                              <button
                                type="button"
                                onClick={(e) => {
                                  e.stopPropagation();
                                  void execDryAction(`Stage ${st.sym}`, {
                                    action: "stage_paper",
                                    sym: st.sym,
                                    tf: st.tf || "4H",
                                    side: st.side || "long",
                                    entry: Number(st.entry),
                                    sl: Number(st.sl),
                                    tp: Number(st.tp),
                                    setup_type: st.setup_type || "ML_SETUP",
                                    order_type: st.order_type || "MARKET",
                                  });
                                }}
                                className="px-1.5 py-0.5 rounded bg-sky-500/20 hover:bg-sky-500/35 border border-sky-400/35 text-[9.5px] font-bold text-sky-200"
                              >
                                + Paper
                              </button>
                            </div>
                          </div>
                        );
                      })}
                    </div>
                  )}
                </div>

                {/* Open Paper & MT5 Book */}
                <div className="p-2 rounded-xl bg-[#060913]/80 border border-sky-400/[0.14] space-y-1.5">
                  <div className="flex items-center justify-between">
                    <span className="font-sans font-bold text-[#eef4ff] text-[11px]">
                      Active Positions — Paper ({activeDryTrades.length}) · MT5 ({(le.open_positions || []).length})
                    </span>
                    <span className="text-[9.5px] text-[#9db0d1]">
                      Net After Cost:{" "}
                      <strong className={Number(pnl.dry_net_after_cost_usd || 0) >= 0 ? "text-[#00e5a8]" : "text-[#ff8aa6]"}>
                        {Number(pnl.dry_net_after_cost_usd || 0) >= 0 ? "+" : ""}{fmtUsd(Number(pnl.dry_net_after_cost_usd || 0))}
                      </strong>
                      {" "}(Est Fees {fmtUsd(Number(pnl.dry_est_costs_usd || 0))})
                    </span>
                  </div>
                  {activeDryTrades.length === 0 && (le.open_positions || []).length === 0 ? (
                    <div className="py-2 text-[#64789c] font-sans text-[10.5px]">
                      No open paper or MT5 positions. Click <strong>Sim 14d</strong> above or <strong>+ Paper</strong> on any signal card to stage paper positions.
                    </div>
                  ) : (
                    <div className="space-y-1 max-h-[135px] overflow-y-auto pr-1">
                      {activeDryTrades.map((tr: any) => {
                        const upnl = Number(tr.unrealized_pnl_usd || 0);
                        const effSl = Number(tr.trail_sl || tr.sl_price || 0);
                        return (
                          <div
                            key={`dry-open-${tr.id}`}
                            onClick={() => jumpSymTf(tr.sym, tr.tf)}
                            className="flex items-center justify-between gap-2 px-2 py-1 rounded bg-[#0f172a] hover:bg-sky-500/15 cursor-pointer border border-sky-400/[0.12]"
                          >
                            <div className="truncate">
                              <span className="px-1 py-0.2 rounded bg-amber-400/15 text-amber-300 text-[9px] font-bold mr-1">
                                {tr.status === "DRY_PENDING" ? "LIM" : "PAPER"}
                              </span>
                              <strong className="text-[#eef4ff]">{tr.sym}</strong>{" "}
                              <span className="text-sky-300">{tr.tf}</span>{" "}
                              <span className={tr.side === "long" ? "text-[#00e5a8] font-bold" : "text-[#ff8aa6] font-bold"}>
                                {String(tr.side || "").toUpperCase()}
                              </span>{" "}
                              <span className="text-[#9db0d1]">{tr.setup_type}</span>
                            </div>
                            <div className="flex items-center gap-1.5 shrink-0">
                              <span>@{fmtPx(Number(tr.entry_price || 0))}</span>
                              <span className="text-[#ff8aa6]">SL {fmtPx(effSl)}</span>
                              <span className="text-cyan-300 text-[9.5px]">{tr.trail_phase || "INIT"}</span>
                              <strong className={upnl >= 0 ? "text-[#00e5a8]" : "text-[#ff3b6b]"}>
                                {upnl >= 0 ? "+" : ""}{fmtUsd(upnl)}
                              </strong>
                              <button
                                type="button"
                                onClick={(e) => {
                                  e.stopPropagation();
                                  void execDryAction(`Close #${tr.id}`, { action: "close_trade", trade_id: tr.id });
                                }}
                                className="px-1.5 py-0.5 rounded bg-rose-500/20 hover:bg-rose-500/35 border border-rose-400/35 text-[9px] font-bold text-rose-200"
                              >
                                {tr.status === "DRY_PENDING" ? "Cancel" : "Close"}
                              </button>
                            </div>
                          </div>
                        );
                      })}
                      {(le.open_positions || []).map((p: any, i: number) => {
                        const logicalSl = Number(p.logical_sl || 0);
                        const srvSl = Number(p.sl || p.server_sl || 0);
                        const liveBid = Number(p.live_bid || 0);
                        const netPnl = Number(p.pnl ?? p.profit ?? 0);
                        const swapVal = Number(p.swap || 0);
                        const rNowVal = Number(p.risk_usd || 0) > 0 ? Number(p.r_now ?? (netPnl / Number(p.risk_usd))) : 0;
                        const isAuto = Number(p.magic || 0) === 42010;
                        const isShortPos = String(p.side || "").toLowerCase() === "short";
                        const slMode = String(p.sl_mode || (logicalSl > 0 ? "BID_LOGICAL" : srvSl > 0 ? "MT5_SERVER" : "NAKED"));
                        const bidGap = logicalSl > 0 && liveBid > 0
                          ? (isShortPos ? logicalSl - liveBid : liveBid - logicalSl)
                          : null;
                        return (
                          <div
                            key={`mt5-${p.ticket ?? i}`}
                            onClick={() => p.sym && jumpSymTf(String(p.sym), "30M")}
                            className="flex flex-col gap-0.5 px-2 py-1.5 rounded bg-[#0f172a]/90 hover:bg-sky-500/15 cursor-pointer border border-emerald-400/25"
                          >
                            <div className="flex items-center justify-between gap-2 flex-wrap">
                              <div className="flex items-center gap-1.5 flex-wrap">
                                <span className={`px-1 py-0.2 rounded text-[9px] font-bold ${isAuto ? "bg-emerald-500/25 text-[#00e5a8] border border-emerald-400/35" : "bg-sky-500/20 text-sky-200 border border-sky-400/30"}`}>
                                  {isAuto ? "MT5 AUTO" : "MT5 MANUAL"}
                                </span>
                                <span className={`px-1 py-0.2 rounded text-[9px] font-bold ${
                                  slMode === "BID_LOGICAL"
                                    ? "bg-cyan-500/20 text-cyan-200 border border-cyan-400/30"
                                    : slMode === "NAKED"
                                    ? "bg-rose-500/25 text-rose-200 border border-rose-400/40"
                                    : "bg-white/[0.06] text-[#9db0d1]"
                                }`}>
                                  {slMode === "BID_LOGICAL" ? "BID-SL 0.5s" : slMode === "NAKED" ? "NO SL !" : "MT5 SL"}
                                </span>
                                <strong className="text-[#eef4ff]">{p.symbol}</strong>
                                <span className={isShortPos ? "text-[#ff8aa6] font-bold" : "text-[#00e5a8] font-bold"}>
                                  {String(p.side || "").toUpperCase()}
                                </span>
                                <span className="text-[#9db0d1]">{p.volume} @{fmtPx(Number(p.entry || 0))}</span>
                                {liveBid > 0 && <span className="text-sky-300">Bid {fmtPx(liveBid)}</span>}
                              </div>
                              <div className="flex items-center gap-2 shrink-0">
                                {Number(p.risk_usd || 0) > 0 && (
                                  <span className="text-[#9db0d1]">Risk {fmtUsd(Number(p.risk_usd))}</span>
                                )}
                                <strong className={netPnl >= 0 ? "text-[#00e5a8]" : "text-[#ff3b6b]"}>
                                  {netPnl >= 0 ? "+" : ""}{fmtUsd(netPnl)}
                                  {Number(p.risk_usd || 0) > 0 ? ` (${rNowVal >= 0 ? "+" : ""}${rNowVal.toFixed(2)}R)` : ""}
                                </strong>
                              </div>
                            </div>
                            <div className="flex items-center gap-2.5 flex-wrap text-[9.5px] text-[#9db0d1]">
                              {logicalSl > 0 ? (
                                <>
                                  <span className="text-[#ff8aa6]" title="Terminal closes trade at market the instant MT5 Bid touches this exact price">
                                    <strong>Bid SL</strong> {fmtPx(logicalSl)}
                                    {bidGap != null && ` (gap ${bidGap >= 0 ? "+" : ""}${fmtPx(bidGap)})`}
                                  </span>
                                  {srvSl > 0 && Math.abs(srvSl - logicalSl) > 1e-9 && (
                                    <span className="text-amber-300/90" title="Spread-cushioned catastrophic stop parked on MT5 server">
                                      Srv Shield {fmtPx(srvSl)}
                                    </span>
                                  )}
                                </>
                              ) : srvSl > 0 ? (
                                <span className="text-[#ff8aa6]">MT5 SL {fmtPx(srvSl)}</span>
                              ) : (
                                <span className="text-rose-300 font-bold">No server SL (#{p.ticket} · magic={p.magic ?? 0})</span>
                              )}
                              {Number(p.tp || 0) > 0 && <span className="text-[#00e5a8]">TP {fmtPx(Number(p.tp))}</span>}
                              {Number(p.spread_bps || 0) > 0 && <span>Sp {Number(p.spread_bps).toFixed(1)}bps</span>}
                              {Math.abs(swapVal) > 1e-4 && <span>Swap {swapVal >= 0 ? "+" : ""}{fmtUsd(swapVal)}</span>}
                              {p.sl_phase && p.sl_phase !== "MANUAL" && <span className="text-cyan-300">{p.sl_phase}</span>}
                            </div>
                          </div>
                        );
                      })}
                    </div>
                  )}
                </div>
              </div>

              {/* Right Column: Strategy Attribution + Breaker / Audit Counters */}
              <div className="flex flex-col gap-2">
                <div className="p-2 rounded-xl bg-[#060913]/80 border border-sky-400/[0.14] space-y-1.5">
                  <div className="flex items-center justify-between">
                    <span className="font-sans font-bold text-[#eef4ff] text-[11px]">Strategy Family Attribution (SQLite)</span>
                    <button
                      type="button"
                      onClick={() => setLiveSubTab("blotter")}
                      className="text-[9.5px] text-sky-300 hover:underline"
                    >
                      Open Full Blotter →
                    </button>
                  </div>
                  {(le.strategy_breakdown || []).length === 0 ? (
                    <div className="py-2 text-[#64789c] font-sans text-[10.5px]">
                      No strategy trades recorded yet. Run <strong>Sim 14d</strong> to evaluate causal multi-strategy attribution.
                    </div>
                  ) : (
                    <div className="overflow-x-auto max-h-[145px]">
                      <table className="w-full text-left text-[10px]">
                        <thead className="text-[#64789c] border-b border-white/[0.08]">
                          <tr>
                            <th className="py-0.5 pr-2">Setup Family</th>
                            <th className="py-0.5 px-1.5 text-right">Trd</th>
                            <th className="py-0.5 px-1.5 text-right">WR%</th>
                            <th className="py-0.5 px-1.5 text-right">PF</th>
                            <th className="py-0.5 px-1.5 text-right">Avg R</th>
                            <th className="py-0.5 pl-1.5 text-right">Total PnL</th>
                          </tr>
                        </thead>
                        <tbody className="divide-y divide-white/[0.05]">
                          {(le.strategy_breakdown || []).map((sb: any) => (
                            <tr key={sb.setup_type} className="hover:bg-white/[0.03]">
                              <td className="py-1 pr-2 font-bold text-sky-200">{sb.setup_type}</td>
                              <td className="py-1 px-1.5 text-right">{sb.trades}{sb.open > 0 ? ` (${sb.open}o)` : ""}</td>
                              <td className="py-1 px-1.5 text-right">{Number(sb.wr_pct || 0).toFixed(0)}%</td>
                              <td className="py-1 px-1.5 text-right text-cyan-300">{Number(sb.pf || 0).toFixed(2)}</td>
                              <td className="py-1 px-1.5 text-right">{Number(sb.avg_r || 0) >= 0 ? "+" : ""}{Number(sb.avg_r || 0).toFixed(2)}R</td>
                              <td className={`py-1 pl-1.5 text-right font-bold ${Number(sb.total_pnl_usd || 0) >= 0 ? "text-[#00e5a8]" : "text-[#ff3b6b]"}`}>
                                {Number(sb.total_pnl_usd || 0) >= 0 ? "+" : ""}{fmtUsd(Number(sb.total_pnl_usd || 0))}
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  )}
                </div>

                {/* Interlocks & Log Event Telemetry */}
                <div className="p-2 rounded-xl bg-[#060913]/80 border border-sky-400/[0.14] space-y-1.5">
                  <div className="flex items-center justify-between">
                    <span className="font-sans font-bold text-[#eef4ff] text-[11px]">Risk Interlocks & Structured Audit Counters</span>
                    <button
                      type="button"
                      onClick={() => setLiveSubTab("logs")}
                      className="text-[9.5px] text-sky-300 hover:underline"
                    >
                      Inspect Logs →
                    </button>
                  </div>
                  <div className="grid grid-cols-2 sm:grid-cols-5 gap-1.5 text-[9.5px]">
                    <div className="px-2 py-1 rounded bg-[#0f172a] border border-white/[0.06]">
                      <div className="text-[#64789c]">MT5 Probe</div>
                      <div className="font-bold text-amber-300 truncate" title={le.mt5_status?.reason || "MT5_OFFLINE"}>
                        {le.mt5_status?.reason || "MT5_OFFLINE"}
                      </div>
                    </div>
                    <div className="px-2 py-1 rounded bg-[#0f172a] border border-white/[0.06]">
                      <div className="text-[#64789c]">Bid-SL Monitor</div>
                      <div
                        className={`font-bold truncate ${le.sl_monitor?.active ? "text-cyan-300" : "text-[#9db0d1]"}`}
                        title={`Continuous ${le.sl_monitor?.interval_ms ?? 500}ms Bid-touch loop · ${le.sl_monitor?.checks_total ?? 0} ticks checked · ${le.sl_monitor?.hits_closed ?? 0} SL closes`}
                      >
                        {le.sl_monitor?.active ? `${le.sl_monitor?.interval_ms ?? 500}ms · ${le.sl_monitor?.tracked_positions ?? 0} trk` : "STANDBY"}
                        {(le.sl_monitor?.hits_closed ?? 0) > 0 ? ` (${le.sl_monitor.hits_closed} hit)` : ""}
                      </div>
                    </div>
                    <div className="px-2 py-1 rounded bg-[#0f172a] border border-white/[0.06]">
                      <div className="text-[#64789c]">Circuit Breaker</div>
                      <div className={`font-bold ${le.breaker_state?.tripped_reason || le.breaker_state?.tripped ? "text-rose-300" : "text-[#00e5a8]"}`}>
                        {le.breaker_state?.tripped_reason || le.breaker_state?.tripped || "NOMINAL"}
                      </div>
                    </div>
                    <div className="px-2 py-1 rounded bg-[#0f172a] border border-white/[0.06]">
                      <div className="text-[#64789c]">Consec Losses</div>
                      <div className="font-bold text-[#eef4ff]">
                        {le.breaker_state?.consec_losses ?? 0} / 4 max
                      </div>
                    </div>
                    <div className="px-2 py-1 rounded bg-[#0f172a] border border-white/[0.06]">
                      <div className="text-[#64789c]">ML Ensemble</div>
                      <div className="font-bold text-cyan-300 truncate">
                        {le.model_info?.version || "Z2_BOS_LIVE"}
                      </div>
                    </div>
                  </div>
                  <div className="flex items-center gap-1 flex-wrap pt-0.5">
                    {Object.entries(le.log_counts || {}).map(([evKey, cnt]) => (
                      <button
                        key={evKey}
                        type="button"
                        onClick={() => {
                          setLogEventFilter(evKey);
                          setLiveSubTab("logs");
                        }}
                        className="px-1.5 py-0.5 rounded bg-white/[0.05] hover:bg-sky-500/20 text-[9.5px] text-[#9db0d1]"
                      >
                        <strong className="text-sky-300">{evKey}</strong>: {String(cnt)}
                      </button>
                    ))}
                  </div>
                </div>
              </div>
            </div>
          )}

          {/* SUB-TAB 2: UNIVERSE MATRIX (ALL 39 MULTI-TF SLOTS) */}
          {liveSubTab === "scanner" && (
            <div className="flex flex-col flex-1 min-h-0">
              <div className="flex items-center justify-between gap-2 px-3 py-1 bg-[#060913]/45 border-b border-white/[0.06] shrink-0 flex-wrap text-[10px]">
                <div className="flex items-center gap-1">
                  {([
                    ["ALL", "All Slots"],
                    ["READY", "ML Ready"],
                    ["ML_FILTERED", "ML Filtered"],
                    ["EXCLUDED", "Profile Excluded"],
                    ["NO_WALL", "No Wall Match"],
                  ] as const).map(([fid, flbl]) => (
                    <button
                      key={fid}
                      type="button"
                      onClick={() => setScannerStatusFilter(fid)}
                      className={`px-2 py-0.5 rounded font-bold ${
                        scannerStatusFilter === fid ? "bg-sky-500 text-white" : "bg-white/[0.04] text-[#9db0d1]"
                      }`}
                    >
                      {flbl}
                    </button>
                  ))}
                </div>
                <div className="flex items-center gap-1 px-2 py-0.5 rounded bg-[#060913] border border-sky-400/[0.16]">
                  <Search className="w-3 h-3 text-[#64789c]" />
                  <input
                    value={scannerSearch}
                    onChange={(e) => setScannerSearch(e.target.value)}
                    placeholder="Search symbol / setup..."
                    className="bg-transparent text-[10.5px] text-[#eef4ff] placeholder-[#64789c] focus:outline-none w-36"
                  />
                </div>
              </div>
              <div className="overflow-auto flex-1 font-mono text-[10.5px]">
                <table className="w-full text-left border-collapse">
                  <thead className="sticky top-0 bg-[#0a101d] border-b border-sky-400/[0.14] text-[#64789c] uppercase text-[9.5px]">
                    <tr>
                      <th className="px-2.5 py-1.5">Symbol</th>
                      <th className="px-2 py-1.5">TF</th>
                      <th className="px-2 py-1.5">Regime</th>
                      <th className="px-2 py-1.5 text-right">Close</th>
                      <th className="px-2 py-1.5 text-right">EMA233</th>
                      <th className="px-2 py-1.5 text-right">Walls</th>
                      <th className="px-2 py-1.5">Candidate Setup</th>
                      <th className="px-2 py-1.5 text-right">Entry / SL / TP</th>
                      <th className="px-2 py-1.5 text-right">E[R] / Thr</th>
                      <th className="px-2.5 py-1.5">Status</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-sky-400/[0.06]">
                    {filteredScannerSlots.map((sl: any, idx: number) => {
                      const st = String(sl.status || "");
                      const erV = sl.expected_r ?? sl.ml_prob;
                      const thrV = sl.er_thr ?? sl.ml_thr;
                      return (
                        <tr
                          key={`${sl.sym}-${sl.tf}-${sl.setup_type || "none"}-${idx}`}
                          onClick={() => jumpSymTf(sl.sym, sl.tf)}
                          className="hover:bg-sky-500/[0.08] cursor-pointer"
                        >
                          <td className="px-2.5 py-1 font-bold text-[#eef4ff]">{sl.sym}</td>
                          <td className="px-2 py-1 text-sky-300">{sl.tf}</td>
                          <td className={`px-2 py-1 font-bold ${sl.regime === "long" || sl.side === "long" ? "text-[#00e5a8]" : "text-[#ff8aa6]"}`}>
                            {String(sl.side || sl.regime || "--").toUpperCase()}
                          </td>
                          <td className="px-2 py-1 text-right">{sl.close ? fmtPx(Number(sl.close)) : "--"}</td>
                          <td className="px-2 py-1 text-right text-[#9db0d1]">{sl.ema233 ? fmtPx(Number(sl.ema233)) : "--"}</td>
                          <td className="px-2 py-1 text-right">{sl.walls_count ?? 0}</td>
                          <td className="px-2 py-1 text-cyan-200">{sl.setup_type || "—"}</td>
                          <td className="px-2 py-1 text-right">
                            {sl.entry ? `${fmtPx(Number(sl.entry))} / ${fmtPx(Number(sl.sl || 0))} / ${fmtPx(Number(sl.tp || 0))}` : "—"}
                          </td>
                          <td className="px-2 py-1 text-right">
                            {erV != null ? `${Number(erV) >= 0 ? "+" : ""}${Number(erV).toFixed(2)} / ${Number(thrV || 0).toFixed(2)}` : "—"}
                          </td>
                          <td className="px-2.5 py-1">
                            <span className={`px-1.5 py-0.5 rounded text-[9.5px] font-bold ${
                              st === "READY_SETUP" && sl.ml_pass
                                ? "bg-emerald-500/20 text-emerald-200"
                                : st === "READY_SETUP"
                                ? "bg-amber-500/15 text-amber-300"
                                : st === "PROFILE_EXCLUDED"
                                ? "bg-purple-500/15 text-purple-200"
                                : "bg-white/[0.05] text-[#9db0d1]"
                            }`}>
                              {st === "READY_SETUP" && !sl.ml_pass ? "ML_FILTERED" : st}
                            </span>
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            </div>
          )}

          {/* SUB-TAB 3: SQLITE TRADE BLOTTER */}
          {liveSubTab === "blotter" && (
            <div className="flex flex-col flex-1 min-h-0">
              <div className="flex items-center justify-between gap-2 px-3 py-1 bg-[#060913]/45 border-b border-white/[0.06] shrink-0 flex-wrap text-[10px]">
                <div className="flex items-center gap-1">
                  {(["ALL", "OPEN", "CLOSED"] as const).map((stf) => (
                    <button
                      key={stf}
                      type="button"
                      onClick={() => setBlotterStatusFilter(stf)}
                      className={`px-2 py-0.5 rounded font-bold ${
                        blotterStatusFilter === stf ? "bg-sky-500 text-white" : "bg-white/[0.04] text-[#9db0d1]"
                      }`}
                    >
                      {stf}
                    </button>
                  ))}
                  <div className="flex items-center gap-1 px-2 py-0.5 rounded bg-[#060913] border border-sky-400/[0.16] ml-1">
                    <Search className="w-3 h-3 text-[#64789c]" />
                    <input
                      value={blotterSearch}
                      onChange={(e) => setBlotterSearch(e.target.value)}
                      placeholder="Filter blotter..."
                      className="bg-transparent text-[10.5px] text-[#eef4ff] placeholder-[#64789c] focus:outline-none w-32"
                    />
                  </div>
                </div>
                <div className="flex items-center gap-1.5">
                  <button
                    type="button"
                    onClick={exportBlotterCsv}
                    className="inline-flex items-center gap-1 px-2 py-0.5 rounded bg-white/[0.06] hover:bg-white/10 text-[#eef4ff] font-semibold"
                  >
                    <Download className="w-3 h-3" /> CSV
                  </button>
                  <button
                    type="button"
                    disabled={Boolean(dryBusy)}
                    onClick={() => {
                      if (window.confirm("Clear all DRY paper trades from SQLite? (LIVE trades are never touched.)")) {
                        void execDryAction("Reset dry ledger", { action: "clear_dry_trades" });
                      }
                    }}
                    className="px-2 py-0.5 rounded bg-rose-500/15 hover:bg-rose-500/25 border border-rose-400/30 text-rose-200 font-bold"
                  >
                    Reset Dry Ledger
                  </button>
                </div>
              </div>

              <div className="overflow-auto flex-1 font-mono text-[10.5px]">
                <table className="w-full text-left border-collapse">
                  <thead className="sticky top-0 bg-[#0a101d] border-b border-sky-400/[0.14] text-[#64789c] uppercase text-[9.5px]">
                    <tr>
                      <th className="px-2 py-1.5">#</th>
                      <th className="px-2 py-1.5">Mode</th>
                      <th className="px-2 py-1.5">Market</th>
                      <th className="px-2 py-1.5">Side</th>
                      <th className="px-2 py-1.5">Setup Family</th>
                      <th className="px-2 py-1.5 text-right">Entry</th>
                      <th className="px-2 py-1.5 text-right">SL / Trail</th>
                      <th className="px-2 py-1.5 text-right">TP</th>
                      <th className="px-2 py-1.5 text-right">Exit / Mark</th>
                      <th className="px-2 py-1.5 text-right">Risk $</th>
                      <th className="px-2 py-1.5 text-right">MFE / MAE</th>
                      <th className="px-2 py-1.5">Status / Phase</th>
                      <th className="px-2 py-1.5 text-right">PnL (R)</th>
                      <th className="px-2 py-1.5">Opened</th>
                      <th className="px-2 py-1.5 text-right">Action</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-sky-400/[0.06]">
                    {filteredBlotterTrades.length === 0 ? (
                      <tr>
                        <td colSpan={15} className="py-6 text-center text-[#64789c] font-sans">
                          No trades match filter. Click <strong>Sim 14d</strong> above to populate causal Dry-Run paper trades.
                        </td>
                      </tr>
                    ) : (
                      filteredBlotterTrades.map((tr: any) => {
                        const isClosed = String(tr.status || "").includes("CLOSED") || String(tr.status || "").includes("EXPIRED") || String(tr.status || "").includes("CANCEL");
                        const netPnl = isClosed ? Number(tr.realized_pnl_usd || 0) : Number(tr.unrealized_pnl_usd || 0);
                        const rVal = isClosed && tr.realized_r != null ? Number(tr.realized_r) : (Number(tr.risk_usd || 0) > 0 ? netPnl / Number(tr.risk_usd) : 0);
                        const effSl = Number(tr.trail_sl || tr.sl_price || 0);
                        const markOrExit = isClosed ? tr.exit_price : tr.mark_price;
                        const canCloseDry = tr.mode === "DRY" && (tr.status === "DRY_OPEN" || tr.status === "DRY_PENDING");
                        return (
                          <tr
                            key={tr.id}
                            onClick={() => jumpSymTf(tr.sym, tr.tf)}
                            className="hover:bg-sky-500/[0.08] cursor-pointer"
                          >
                            <td className="px-2 py-1 text-[#64789c]">{tr.id}</td>
                            <td className="px-2 py-1">
                              <span className={`px-1.5 py-0.2 rounded text-[9.5px] font-bold ${
                                tr.mode === "LIVE" ? "bg-emerald-500/20 text-emerald-200" : "bg-amber-400/15 text-amber-300"
                              }`}>
                                {tr.mode}
                              </span>
                            </td>
                            <td className="px-2 py-1 font-bold text-[#eef4ff]">{tr.sym} <span className="text-sky-300 font-normal">{tr.tf}</span></td>
                            <td className={`px-2 py-1 font-bold ${tr.side === "long" ? "text-[#00e5a8]" : "text-[#ff8aa6]"}`}>
                              {String(tr.side || "").toUpperCase()}
                            </td>
                            <td className="px-2 py-1 text-cyan-200">{tr.setup_type}</td>
                            <td className="px-2 py-1 text-right">{fmtPx(Number(tr.entry_price || 0))}</td>
                            <td className="px-2 py-1 text-right text-[#ff8aa6]">{effSl > 0 ? fmtPx(effSl) : "--"}</td>
                            <td className="px-2 py-1 text-right text-[#00e5a8]">{tr.tp_price ? fmtPx(Number(tr.tp_price)) : "--"}</td>
                            <td className="px-2 py-1 text-right">{markOrExit ? fmtPx(Number(markOrExit)) : "--"}</td>
                            <td className="px-2 py-1 text-right">{fmtUsd(Number(tr.risk_usd || 0))}</td>
                            <td className="px-2 py-1 text-right text-[#9db0d1]">
                              +{Number(tr.max_r || 0).toFixed(2)}R / {Number(tr.mae_r || 0).toFixed(2)}R
                            </td>
                            <td className="px-2 py-1">
                              <span className="text-[#eef4ff]">{tr.status}</span>
                              {(tr.exit_reason || tr.trail_phase) && (
                                <span className="text-[#64789c] ml-1">· {tr.exit_reason || tr.trail_phase}</span>
                              )}
                            </td>
                            <td className={`px-2 py-1 text-right font-bold ${netPnl >= 0 ? "text-[#00e5a8]" : "text-[#ff3b6b]"}`}>
                              {netPnl >= 0 ? "+" : ""}{fmtUsd(netPnl)} ({rVal >= 0 ? "+" : ""}{rVal.toFixed(2)}R)
                            </td>
                            <td className="px-2 py-1 text-[#9db0d1] whitespace-nowrap">{fmtTsShort(tr.opened_ts)}</td>
                            <td className="px-2 py-1 text-right">
                              {canCloseDry && (
                                <button
                                  type="button"
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    void execDryAction(`Close #${tr.id}`, { action: "close_trade", trade_id: tr.id });
                                  }}
                                  className="px-1.5 py-0.5 rounded bg-rose-500/20 hover:bg-rose-500/35 border border-rose-400/35 text-[9.5px] font-bold text-rose-200"
                                >
                                  {tr.status === "DRY_PENDING" ? "Cancel" : "Close"}
                                </button>
                              )}
                            </td>
                          </tr>
                        );
                      })
                    )}
                  </tbody>
                </table>
              </div>
            </div>
          )}

          {/* SUB-TAB 3.5: PER-ASSET SL FORENSIC AUDIT & GUARDRAILS */}
          {liveSubTab === "sl_audit" && (() => {
            const slReport = le.asset_sl_audit || {};
            const slSummary = slReport.summary || {};
            const allAssets: any[] = Array.isArray(slReport.assets) ? slReport.assets : [];
            const q = slAuditSearch.trim().toLowerCase();
            const filteredSl = allAssets.filter((a: any) => {
              if (slAuditFilter === "QUARANTINED" && !a.quarantine) return false;
              if (slAuditFilter === "CD12H" && !(Number(a.cooldown_hours || 0) > 0)) return false;
              if (slAuditFilter === "MAXZ" && a.max_z == null) return false;
              if (slAuditFilter === "HEALTHY" && a.status !== "HEALTHY") return false;
              if (slAuditFilter === "GUARDED" && a.status === "HEALTHY") return false;
              if (q) {
                const txt = `${a.sym || ""} ${a.asset_class || ""} ${a.dominant_leak || ""} ${(a.rules || []).join(" ")}`.toLowerCase();
                if (!txt.includes(q)) return false;
              }
              return true;
            });
            return (
              <div className="flex flex-col flex-1 min-h-0">
                <div className="flex items-center justify-between gap-2 px-3 py-1.5 bg-[#060913]/55 border-b border-white/[0.06] shrink-0 flex-wrap text-[10px]">
                  <div className="flex items-center gap-1 flex-wrap">
                    {([
                      ["ALL", `All (${allAssets.length})`],
                      ["GUARDED", `Guarded (${allAssets.filter((x: any) => x.status !== "HEALTHY").length})`],
                      ["QUARANTINED", `Quarantined (${slSummary.quarantined_count ?? 0})`],
                      ["CD12H", `12h Cooldown (${slSummary.cooldown_12h_count ?? 0})`],
                      ["MAXZ", `MaxZ<3.5 (${slSummary.max_z_capped_count ?? 0})`],
                      ["HEALTHY", "Healthy"],
                    ] as const).map(([fk, fl]) => (
                      <button
                        key={fk}
                        type="button"
                        onClick={() => setSlAuditFilter(fk)}
                        className={`px-2 py-0.5 rounded font-bold ${
                          slAuditFilter === fk ? "bg-sky-500 text-white" : "bg-white/[0.04] text-[#9db0d1] hover:text-white"
                        }`}
                      >
                        {fl}
                      </button>
                    ))}
                    <div className="flex items-center gap-1 px-2 py-0.5 rounded bg-[#060913] border border-sky-400/[0.16] ml-1">
                      <Search className="w-3 h-3 text-[#64789c]" />
                      <input
                        value={slAuditSearch}
                        onChange={(e) => setSlAuditSearch(e.target.value)}
                        placeholder="Search asset, leak, rule..."
                        className="bg-transparent text-[10.5px] text-[#eef4ff] placeholder-[#64789c] focus:outline-none w-36"
                      />
                    </div>
                  </div>
                  <span className="font-mono text-[#9db0d1]">
                    Side Blocked: <b>{slSummary.side_blocked_count ?? 0}</b> · Throttled 0.5x: <b>{slSummary.throttled_count ?? 0}</b>
                  </span>
                </div>
                <div className="overflow-auto flex-1">
                  <table className="w-full text-left border-collapse text-[10.5px] font-mono">
                    <thead className="sticky top-0 bg-[#0a101d] z-10 border-b border-sky-400/[0.14] text-[#64789c] uppercase text-[9.5px]">
                      <tr>
                        <th className="px-2.5 py-1.5">Asset</th>
                        <th className="px-2 py-1.5">Class</th>
                        <th className="px-2 py-1.5 text-right">Active W/L (Sum R)</th>
                        <th className="px-2 py-1.5 text-right">Full W/L (WR% · Sum R)</th>
                        <th className="px-2 py-1.5 text-right">PF</th>
                        <th className="px-2 py-1.5 text-right">12h Re-entry</th>
                        <th className="px-2 py-1.5 text-right">Z &ge; 3.5</th>
                        <th className="px-2 py-1.5 text-right">MFE&ge;1.25&rarr;SL</th>
                        <th className="px-2 py-1.5">Primary Leak</th>
                        <th className="px-2.5 py-1.5">Active Guardrails</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-sky-400/[0.06]">
                      {filteredSl.length === 0 ? (
                        <tr>
                          <td colSpan={10} className="py-6 text-center text-[#64789c] font-sans">
                            No per-asset SL records match current filter.
                          </td>
                        </tr>
                      ) : (
                        filteredSl.map((a: any) => {
                          const isCurrent = String(a.sym || "").toUpperCase() === String(s.sym || "").toUpperCase().replace(/USDT$/, "");
                          return (
                            <tr
                              key={a.sym}
                              onClick={() => jumpSymTf(a.sym, "30M")}
                              className={`cursor-pointer hover:bg-sky-500/[0.10] ${isCurrent ? "bg-sky-500/[0.12]" : ""}`}
                            >
                              <td className="px-2.5 py-1 font-bold text-[#eef4ff]">{a.sym}</td>
                              <td className="px-2 py-1 text-[#9db0d1]">{a.asset_class || "CRYPTO"}</td>
                              <td className={`px-2 py-1 text-right font-semibold ${Number(a.active_sum_r || 0) >= 0 ? "text-[#00e5a8]" : "text-[#ff8aa6]"}`}>
                                {a.active_n ? `${a.active_wins}/${a.active_losses} (${Number(a.active_sum_r) >= 0 ? "+" : ""}${Number(a.active_sum_r).toFixed(1)}R)` : "—"}
                              </td>
                              <td className={`px-2 py-1 text-right font-semibold ${Number(a.sum_r || 0) >= 0 ? "text-[#00e5a8]" : "text-[#ff8aa6]"}`}>
                                {a.wins}/{a.losses} ({Number(a.wr_pct || 0).toFixed(0)}% · {Number(a.sum_r || 0) >= 0 ? "+" : ""}{Number(a.sum_r || 0).toFixed(1)}R)
                              </td>
                              <td className="px-2 py-1 text-right text-cyan-300">{Number(a.pf || 0).toFixed(2)}</td>
                              <td className={`px-2 py-1 text-right ${Number(a.re12_sum_r || 0) < 0 ? "text-[#ff8aa6]" : "text-[#9db0d1]"}`}>
                                {a.re12_n ? `${a.re12_wins}/${a.re12_n} (${Number(a.re12_sum_r) >= 0 ? "+" : ""}${Number(a.re12_sum_r).toFixed(1)}R)` : "—"}
                              </td>
                              <td className={`px-2 py-1 text-right ${Number(a.z35_sum_r || 0) < 0 ? "text-[#ff8aa6]" : "text-[#9db0d1]"}`}>
                                {a.z35_n ? `${a.z35_wins}/${a.z35_n} (${Number(a.z35_sum_r) >= 0 ? "+" : ""}${Number(a.z35_sum_r).toFixed(1)}R)` : "—"}
                              </td>
                              <td className="px-2 py-1 text-right text-amber-200">{a.losses ? `${a.mfe_125_rev_n}/${a.losses}` : "—"}</td>
                              <td className="px-2 py-1 text-[#cbd5e1]">{a.dominant_leak}</td>
                              <td className="px-2.5 py-1">
                                <div className="flex items-center gap-1 flex-wrap">
                                  {(a.rules || ["PASS"]).map((r: string) => (
                                    <span
                                      key={r}
                                      className={`px-1.5 py-0.2 rounded text-[9px] font-bold border ${
                                        r === "QUARANTINE"
                                          ? "bg-rose-500/20 text-rose-200 border-rose-400/40"
                                          : r === "PASS"
                                          ? "bg-emerald-500/15 text-[#00e5a8] border-emerald-400/35"
                                          : "bg-amber-500/20 text-amber-200 border-amber-400/35"
                                      }`}
                                    >
                                      {r}
                                    </span>
                                  ))}
                                </div>
                              </td>
                            </tr>
                          );
                        })
                      )}
                    </tbody>
                  </table>
                </div>
              </div>
            );
          })()}

          {/* SUB-TAB 4: STRUCTURED EXECUTION & DRY-RUN AUDIT LOGS */}
          {liveSubTab === "logs" && (
            <div className="flex flex-col flex-1 min-h-0">
              <div className="flex items-center justify-between gap-2 px-3 py-1 bg-[#060913]/45 border-b border-white/[0.06] shrink-0 flex-wrap text-[10px]">
                <div className="flex items-center gap-1 flex-wrap">
                  {(["ALL", "TRADE", "WARN", "ERROR", "INFO"] as const).map((lvl) => (
                    <button
                      key={lvl}
                      type="button"
                      onClick={() => setLogLevelFilter(lvl)}
                      className={`px-2 py-0.5 rounded font-bold ${
                        logLevelFilter === lvl ? "bg-sky-500 text-white" : "bg-white/[0.04] text-[#9db0d1]"
                      }`}
                    >
                      {lvl}
                    </button>
                  ))}
                  <select
                    aria-label="Filter log event type"
                    value={logEventFilter}
                    onChange={(e) => setLogEventFilter(e.target.value)}
                    className="px-1.5 py-0.5 rounded bg-[#0f172a] border border-sky-400/25 text-[10px] font-mono text-sky-200 focus:outline-none ml-1"
                  >
                    <option value="ALL">Event: ALL</option>
                    {["SCAN", "ENTRY", "TRAIL", "LOGICAL_SL_CLOSE", "INTERLOCK", "DRY_SIGNAL", "DRY_STAGE", "DRY_FILL", "DRY_TRAIL", "CLOSE", "ML_FILTER", "BLOCK", "SPREAD_VETO", "MAX_POS", "RISK_VETO", "COOLDOWN", "DRIFT", "SWITCH", "BREAKER"].map((ev) => (
                      <option key={ev} value={ev}>{ev}</option>
                    ))}
                  </select>
                  <div className="flex items-center gap-1 px-2 py-0.5 rounded bg-[#060913] border border-sky-400/[0.16]">
                    <Search className="w-3 h-3 text-[#64789c]" />
                    <input
                      value={logSearch}
                      onChange={(e) => setLogSearch(e.target.value)}
                      placeholder="Search audit logs..."
                      className="bg-transparent text-[10.5px] text-[#eef4ff] placeholder-[#64789c] focus:outline-none w-36"
                    />
                  </div>
                </div>
                <button
                  type="button"
                  onClick={exportLogsJson}
                  className="inline-flex items-center gap-1 px-2 py-0.5 rounded bg-white/[0.06] hover:bg-white/10 text-[#eef4ff] font-semibold"
                >
                  <Download className="w-3 h-3" /> JSON
                </button>
              </div>

              <div className="overflow-auto flex-1 p-2 space-y-1 font-mono text-[10.5px]">
                {filteredLogs.length === 0 ? (
                  <div className="py-6 text-center text-[#64789c] font-sans">
                    No audit log entries match current filter. Click <strong>Scan Now</strong> or <strong>Sim 14d</strong> to generate structured telemetry.
                  </div>
                ) : (
                  filteredLogs.map((lg: any) => {
                    const isExp = expandedLogId === lg.id;
                    const lvl = String(lg.level || "INFO").toUpperCase();
                    const lvlCls =
                      lvl === "ERROR" ? "bg-rose-500/20 text-rose-200 border-rose-400/35" :
                      lvl === "WARN" ? "bg-amber-500/20 text-amber-200 border-amber-400/35" :
                      lvl === "TRADE" ? "bg-emerald-500/20 text-emerald-200 border-emerald-400/35" :
                      "bg-sky-500/15 text-sky-200 border-sky-400/30";
                    return (
                      <div
                        key={lg.id}
                        onClick={() => setExpandedLogId(isExp ? null : lg.id)}
                        className="px-2.5 py-1.5 rounded-lg bg-[#0f172a]/85 hover:bg-[#0f172a] border border-white/[0.06] cursor-pointer"
                      >
                        <div className="flex items-center justify-between gap-2 flex-wrap">
                          <div className="flex items-center gap-1.5 min-w-0 flex-1">
                            <span className="text-[#64789c] shrink-0">{fmtTsShort(lg.ts)}</span>
                            <span className={`px-1.5 py-0.2 rounded border text-[9px] font-bold shrink-0 ${lvlCls}`}>{lvl}</span>
                            <span className="px-1.5 py-0.2 rounded bg-white/[0.06] text-cyan-200 text-[9px] font-bold shrink-0">{lg.event_type}</span>
                            {lg.sym && <strong className="text-[#eef4ff] shrink-0">{lg.sym}</strong>}
                            {lg.tf && <span className="text-sky-300 shrink-0">{lg.tf}</span>}
                            <span className="text-[#dbe7ff] truncate">{lg.message}</span>
                          </div>
                          {lg.payload_json && lg.payload_json !== "{}" && (
                            <span className="text-[9px] text-[#64789c] shrink-0">{isExp ? "▲ Hide JSON" : "▼ JSON"}</span>
                          )}
                        </div>
                        {isExp && lg.payload_json && (
                          <pre className="mt-1.5 p-2 rounded bg-[#060913] border border-sky-400/15 text-[9.5px] text-sky-200 overflow-x-auto">
                            {(() => {
                              try {
                                return JSON.stringify(JSON.parse(lg.payload_json), null, 2);
                              } catch {
                                return lg.payload_json;
                              }
                            })()}
                          </pre>
                        )}
                      </div>
                    );
                  })
                )}
              </div>
            </div>
          )}
        </div>

        {/* TAB 7: STRATEGY LAB — CRM-style per-strategy performance, ranges, enable/disable */}
        {s.studioTab === "strats" && (
          <StrategyPerformancePanel />
        )}
      </motion.section>
  );
});
