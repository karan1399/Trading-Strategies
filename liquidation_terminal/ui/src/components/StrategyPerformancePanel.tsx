import React, { useMemo, useState } from "react";
import { ChevronDown, ChevronUp, Download, Power, Sparkles } from "lucide-react";
import { useShallow } from "zustand/react/shallow";
import { useTerminalStore } from "../store/terminalStore";
import { fmtPx } from "../utils/formatters";
import { readStrategyNotes, strategyFamilyKey, strategyFamilyLabel, writeStrategyNote } from "../utils/strategyPerf";

// Strategy Lab — CRM-style per-strategy performance desk.
// Data source: persistent SQLite dry/live ledger via /api/liq/live-engine (db_trades).
// Range-select how a strategy performed (24H → 6M → ALL), toggle strategies on/off
// (muted strategies stop rendering cards in the signals panel), attach notes, export CSV.

const RANGES: [string, number][] = [
  ["24H", 86400],
  ["10D", 10 * 86400],
  ["1M", 30 * 86400],
  ["3M", 90 * 86400],
  ["6M", 182 * 86400],
  ["ALL", 0],
];

type Agg = {
  key: string;
  trades: any[];
  closed: number;
  open: number;
  pending: number;
  wins: number;
  losses: number;
  wr: number;
  pf: number;
  netUsd: number;
  floatUsd: number;
  totalR: number;
  avgR: number;
  bestR: number;
  worstR: number;
  lastTs: number;
  curve: number[];
};

function aggregate(trades: any[]): Agg | null {
  if (!trades.length) return null;
  const sorted = [...trades].sort((a, b) => Number(a.closed_ts || a.opened_ts || 0) - Number(b.closed_ts || b.opened_ts || 0));
  let wins = 0, losses = 0, grossWin = 0, grossLoss = 0, realized = 0, floatUsd = 0, totalR = 0, closedN = 0, bestR = -Infinity, worstR = Infinity;
  const curve: number[] = [];
  let cum = 0;
  for (const t of sorted) {
    const st = String(t.status || "");
    const isClosed = st === "DRY_CLOSED" || st === "CLOSED";
    const isOpen = st === "DRY_OPEN" || st === "OPEN";
    const isPending = st === "DRY_PENDING" || st === "PENDING";
    if (isClosed) {
      const pnl = Number(t.realized_pnl_usd || 0);
      const r = Number(t.realized_r || 0);
      realized += pnl;
      totalR += r;
      cum += r;
      curve.push(Number(cum.toFixed(3)));
      closedN += 1;
      if (pnl > 0) { wins += 1; grossWin += pnl; } else { losses += 1; grossLoss += Math.abs(pnl); }
      bestR = Math.max(bestR, r);
      worstR = Math.min(worstR, r);
    } else if (isOpen) {
      floatUsd += Number(t.unrealized_pnl_usd || 0);
      const risk = Number(t.risk_usd || 0);
      const r = risk > 0 ? Number(t.unrealized_pnl_usd || 0) / risk : 0;
      totalR += r;
      bestR = Math.max(bestR, r);
      worstR = Math.min(worstR, r);
    }
  }
  const open = sorted.filter((t) => ["DRY_OPEN", "OPEN"].includes(String(t.status))).length;
  const pending = sorted.filter((t) => ["DRY_PENDING", "PENDING"].includes(String(t.status))).length;
  const netUsd = realized + floatUsd;
  return {
    key: "",
    trades: sorted,
    closed: closedN,
    open,
    pending,
    wins,
    losses,
    wr: closedN ? (wins / closedN) * 100 : 0,
    pf: grossLoss > 0 ? grossWin / grossLoss : grossWin > 0 ? 99 : 0,
    netUsd,
    floatUsd,
    totalR,
    avgR: closedN || open ? totalR / Math.max(1, closedN + open) : 0,
    bestR: bestR === -Infinity ? 0 : bestR,
    worstR: worstR === Infinity ? 0 : worstR,
    lastTs: Number(sorted[sorted.length - 1]?.closed_ts || sorted[sorted.length - 1]?.opened_ts || 0),
    curve,
  };
}

function Spark({ points }: { points: number[] }) {
  if (points.length < 2) return <span className="text-[9px] text-[#64789c]">—</span>;
  const W = 88, H = 20, pad = 1;
  const min = Math.min(...points, 0), max = Math.max(...points, 0);
  const span = Math.max(max - min, 1e-9);
  const step = (W - pad * 2) / (points.length - 1);
  const y = (v: number) => pad + (1 - (v - min) / span) * (H - pad * 2);
  const d = points.map((v, i) => `${i === 0 ? "M" : "L"}${(pad + i * step).toFixed(1)},${y(v).toFixed(1)}`).join(" ");
  const last = points[points.length - 1];
  const up = last >= 0;
  return (
    <svg width={W} height={H} className="shrink-0" aria-hidden="true">
      <path d={d} fill="none" stroke={up ? "#00e5a8" : "#ff3b6b"} strokeWidth="1.4" strokeLinejoin="round" />
    </svg>
  );
}

const ageLabel = (ts: number): string => {
  if (!ts) return "—";
  const dt = Math.max(0, Math.floor(Date.now() / 1000) - ts);
  if (dt < 3600) return `${Math.max(1, Math.floor(dt / 60))}m ago`;
  if (dt < 86400) return `${Math.floor(dt / 3600)}h ago`;
  return `${Math.floor(dt / 86400)}d ago`;
};

export const StrategyPerformancePanel = React.memo(function StrategyPerformancePanel() {
  const { liveEngine, mutedStrategies, toggleStrategyMuted } = useTerminalStore(useShallow((s) => ({
    liveEngine: s.liveEngine,
    mutedStrategies: s.mutedStrategies,
    toggleStrategyMuted: s.toggleStrategyMuted,
  })));
  const [range, setRange] = useState("10D");
  const [modeFilter, setModeFilter] = useState<"all" | "DRY" | "LIVE">("all");
  const [expanded, setExpanded] = useState<string | null>(null);
  const [notes, setNotes] = useState<Record<string, string>>(() => readStrategyNotes());

  const allTrades: any[] = liveEngine?.db_trades || [];

  const rows = useMemo(() => {
    const cutoff = RANGES.find(([id]) => id === range)?.[1] || 0;
    const nowS = Math.floor(Date.now() / 1000);
    const scoped = allTrades.filter((t) => {
      if (String(t.status || "") === "DRY_ARCHIVED") return false;
      if (modeFilter !== "all" && String(t.mode) !== modeFilter) return false;
      if (cutoff) {
        const tEnd = Number(t.closed_ts || t.opened_ts || 0);
        if (tEnd && tEnd < nowS - cutoff) return false;
      }
      return true;
    });
    const byFam = new Map<string, any[]>();
    for (const t of scoped) {
      const k = strategyFamilyKey(String(t.setup_type || ""));
      const arr = byFam.get(k) || [];
      arr.push(t);
      byFam.set(k, arr);
    }
    const aggs: Agg[] = [];
    for (const [k, arr] of byFam) {
      const agg = aggregate(arr);
      if (agg) aggs.push({ ...agg, key: k });
    }
    aggs.sort((a, b) => b.netUsd - a.netUsd);
    return aggs;
  }, [allTrades, range, modeFilter]);

  const visibleRows = rows.filter((r) => !mutedStrategies[r.key]);
  const portfolio = aggregate(visibleRows.flatMap((r) => r.trades));

  const exportCsv = () => {
    const hdr = ["id", "mode", "status", "family", "sym", "tf", "side", "entry_price", "sl_price", "tp_price", "risk_usd", "realized_pnl_usd", "unrealized_pnl_usd", "realized_r", "opened_ts", "closed_ts", "exit_reason"];
    const lines = [hdr.join(",")];
    for (const r of visibleRows) {
      for (const t of r.trades) {
        lines.push(hdr.map((h) => {
          const v = h === "family" ? r.key : t[h];
          const s = v == null ? "" : String(v);
          return s.includes(",") || s.includes("\"") ? `"${s.replace(/"/g, "\"\"")}"` : s;
        }).join(","));
      }
    }
    const blob = new Blob([lines.join("\n")], { type: "text/csv" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = `strategy_lab_${range.toLowerCase()}_${new Date().toISOString().slice(0, 10)}.csv`;
    a.click();
    URL.revokeObjectURL(a.href);
  };

  const money = (v: number) => `${v < 0 ? "-$" : "+$"}${Math.abs(v).toFixed(2)}`;
  const toneCls = (v: number) => (v > 0 ? "text-[#00e5a8]" : v < 0 ? "text-[#ff3b6b]" : "text-[#9db0d1]");

  return (
    <div className="flex flex-col flex-1 min-h-0 overflow-hidden">
      {/* Controls ribbon */}
      <div className="flex items-center justify-between flex-wrap gap-1.5 px-3 py-1.5 bg-[#060913]/65 border-b border-sky-400/[0.12] shrink-0">
        <div className="flex items-center gap-1.5 flex-wrap">
          <span className="px-2 py-0.5 rounded-md border bg-violet-400/10 text-violet-200 border-violet-400/35 font-bold text-[10.5px] font-mono">
            STRATEGY LAB
          </span>
          {RANGES.map(([id]) => (
            <button
              key={id}
              type="button"
              onClick={() => setRange(id)}
              className={`px-2 py-0.5 rounded-md text-[10px] font-semibold border transition ${
                range === id ? "bg-sky-500/20 text-sky-200 border-sky-400/45" : "bg-white/[0.03] text-[#9db0d1] border-transparent hover:bg-white/[0.06]"
              }`}
            >
              {id}
            </button>
          ))}
          <span className="w-px h-4 bg-[#1d2b44] mx-0.5" />
          {(["all", "DRY", "LIVE"] as const).map((m) => (
            <button
              key={m}
              type="button"
              onClick={() => setModeFilter(m)}
              className={`px-2 py-0.5 rounded-md text-[10px] font-semibold border transition ${
                modeFilter === m ? "bg-sky-500/20 text-sky-200 border-sky-400/45" : "bg-white/[0.03] text-[#9db0d1] border-transparent hover:bg-white/[0.06]"
              }`}
            >
              {m === "all" ? "All modes" : m}
            </button>
          ))}
        </div>
        <button
          type="button"
          onClick={exportCsv}
          className="inline-flex items-center gap-1 px-2 py-0.5 rounded-md text-[10px] font-semibold border border-sky-400/35 text-sky-200 hover:bg-sky-500/15"
          title="Export visible strategies' trades to CSV"
        >
          <Download size={11} aria-hidden="true" /> CSV
        </button>
      </div>

      {/* Portfolio strip (muted strategies excluded) */}
      <div className="flex items-center gap-3 flex-wrap px-3 py-1.5 bg-[#0a101d]/70 border-b border-sky-400/[0.08] font-mono text-[10.5px] shrink-0">
        {portfolio ? (
          <>
            <span className="text-[#9db0d1]">Portfolio <span className="text-[#eef4ff]">{visibleRows.length}</span> strategies</span>
            <span className="text-[#9db0d1]">Net <b className={toneCls(portfolio.netUsd)}>{money(portfolio.netUsd)}</b></span>
            <span className="text-[#9db0d1]">Float <b className={toneCls(portfolio.floatUsd)}>{money(portfolio.floatUsd)}</b></span>
            <span className="text-[#9db0d1]">ΣR <b className={toneCls(portfolio.totalR)}>{portfolio.totalR >= 0 ? "+" : ""}{portfolio.totalR.toFixed(2)}</b></span>
            <span className="text-[#9db0d1]">WR <b className="text-[#eef4ff]">{portfolio.wr.toFixed(0)}%</b> · {portfolio.wins}W/{portfolio.losses}L</span>
            <span className="text-[#9db0d1]">PF <b className="text-[#eef4ff]">{portfolio.pf >= 99 ? "∞" : portfolio.pf.toFixed(2)}</b></span>
            <span className="text-[#9db0d1]">Open <b className="text-amber-300">{portfolio.open}</b> · Pend <b className="text-[#7f93b8]">{portfolio.pending}</b></span>
            <Spark points={portfolio.curve} />
          </>
        ) : (
          <span className="text-[#9db0d1]">No trades in this range yet — stage signals with + Paper or run Sim 14d to populate the dry ledger.</span>
        )}
      </div>

      {/* Strategy rows */}
      <div className="flex-1 min-h-0 overflow-auto">
        {rows.length === 0 ? (
          <div className="py-8 text-center text-[11px] text-[#64789c]">
            No strategy trades recorded in this window.
          </div>
        ) : (
          <div className="divide-y divide-sky-400/[0.06]">
            {rows.map((r) => {
              const muted = Boolean(mutedStrategies[r.key]);
              const isOpen = expanded === r.key;
              const note = notes[r.key] || "";
              return (
                <div key={r.key} className={muted ? "opacity-55" : ""}>
                  <div
                    role="button"
                    tabIndex={0}
                    onClick={() => setExpanded(isOpen ? null : r.key)}
                    onKeyDown={(e) => { if (e.key === "Enter") setExpanded(isOpen ? null : r.key); }}
                    className="flex items-center gap-2.5 px-3 py-1.5 hover:bg-sky-500/[0.06] cursor-pointer text-[10.5px] font-mono"
                  >
                    {isOpen ? <ChevronUp size={12} className="text-[#7f93b8]" /> : <ChevronDown size={12} className="text-[#7f93b8]" />}
                    <span className="font-bold text-[#eef4ff] min-w-0 truncate" title={strategyFamilyLabel(r.key)}>
                      {strategyFamilyLabel(r.key)}
                    </span>
                    {muted && <span className="px-1 rounded text-[8.5px] font-bold bg-rose-500/15 text-rose-300 border border-rose-400/30">MUTED</span>}
                    <span className="text-[#7f93b8]">{r.trades.length}t · {r.open}o/{r.pending}p</span>
                    <span className={toneCls(r.netUsd)}>{money(r.netUsd)}</span>
                    <span className={toneCls(r.totalR)}>{r.totalR >= 0 ? "+" : ""}{r.totalR.toFixed(2)}R</span>
                    <span className="text-[#7f93b8]">WR {r.wr.toFixed(0)}%</span>
                    <span className="text-[#7f93b8]">PF {r.pf >= 99 ? "∞" : r.pf.toFixed(2)}</span>
                    <span className="text-[#7f93b8]">avg {r.avgR >= 0 ? "+" : ""}{r.avgR.toFixed(2)}R</span>
                    <Spark points={r.curve} />
                    <span className="text-[#64789c] ml-auto shrink-0">last {ageLabel(r.lastTs)}</span>
                    <button
                      type="button"
                      onClick={(e) => { e.stopPropagation(); toggleStrategyMuted(r.key); }}
                      className={`p-1 rounded ${muted ? "text-rose-300 bg-rose-500/10" : "text-[#00e5a8] bg-emerald-500/10"}`}
                      title={muted ? "Enable strategy — restore its signal cards" : "Disable strategy — hide its signal cards"}
                    >
                      <Power size={11} aria-hidden="true" />
                    </button>
                  </div>

                  {isOpen && (
                    <div className="px-3 pb-2 pt-1 bg-[#0a101d]/60 grid grid-cols-1 lg:grid-cols-2 gap-2">
                      <div className="flex flex-col gap-1.5 min-w-0">
                        <div className="grid grid-cols-4 gap-1.5 text-[9.5px] font-mono">
                          <span className="text-[#7f93b8]">Best <b className="text-[#00e5a8]">{r.bestR >= 0 ? "+" : ""}{r.bestR.toFixed(2)}R</b></span>
                          <span className="text-[#7f93b8]">Worst <b className="text-[#ff3b6b]">{r.worstR >= 0 ? "+" : ""}{r.worstR.toFixed(2)}R</b></span>
                          <span className="text-[#7f93b8]">Wins <b className="text-[#00e5a8]">{r.wins}</b></span>
                          <span className="text-[#7f93b8]">Losses <b className="text-[#ff3b6b]">{r.losses}</b></span>
                        </div>
                        <textarea
                          value={note}
                          onChange={(e) => { setNotes((p) => ({ ...p, [r.key]: e.target.value })); writeStrategyNote(r.key, e.target.value); }}
                          placeholder="CRM note: playbooks, regime fit, execution quality reminders…"
                          className="w-full min-h-[44px] resize-y rounded-md bg-[#0c1424] border border-[#1d2b44] px-2 py-1 text-[10px] font-sans text-[#dbe7ff] placeholder:text-[#64789c] focus:outline-none focus:border-sky-400/45"
                        />
                        <div className="flex items-center gap-1.5 text-[9.5px] text-[#7f93b8]">
                          <Sparkles size={10} aria-hidden="true" />
                          {muted ? "Cards from this strategy are hidden in the signals panel." : "Signal cards from this strategy are live in the panel."}
                        </div>
                      </div>
                      <div className="min-w-0 overflow-auto max-h-28 border border-[#1d2b44] rounded-md">
                        <table className="w-full text-left font-mono text-[9.5px]">
                          <thead className="sticky top-0 bg-[#0c1424] text-[#64789c]">
                            <tr>
                              <th className="px-1.5 py-1">Sym</th>
                              <th className="px-1.5 py-1">Side</th>
                              <th className="px-1.5 py-1">Entry</th>
                              <th className="px-1.5 py-1">Status</th>
                              <th className="px-1.5 py-1 text-right">R</th>
                              <th className="px-1.5 py-1 text-right">PnL</th>
                            </tr>
                          </thead>
                          <tbody className="divide-y divide-sky-400/[0.05]">
                            {[...r.trades].reverse().slice(0, 12).map((t) => {
                              const st = String(t.status || "");
                              const isClosed = st === "DRY_CLOSED" || st === "CLOSED";
                              const risk = Number(t.risk_usd || 0);
                              const rNow = isClosed ? Number(t.realized_r || 0) : risk > 0 ? Number(t.unrealized_pnl_usd || 0) / risk : 0;
                              const pnl = isClosed ? Number(t.realized_pnl_usd || 0) : Number(t.unrealized_pnl_usd || 0);
                              return (
                                <tr key={t.id} className="text-[#9db0d1]">
                                  <td className="px-1.5 py-0.5 text-[#dbe7ff]">{t.sym}</td>
                                  <td className={`px-1.5 py-0.5 ${t.side === "long" ? "text-[#00e5a8]" : "text-[#ff3b6b]"}`}>{t.side}</td>
                                  <td className="px-1.5 py-0.5">{fmtPx(Number(t.entry_price || 0))}</td>
                                  <td className="px-1.5 py-0.5 text-[#7f93b8]">{st.replace("DRY_", "")}</td>
                                  <td className={`px-1.5 py-0.5 text-right ${toneCls(rNow)}`}>{rNow >= 0 ? "+" : ""}{rNow.toFixed(2)}</td>
                                  <td className={`px-1.5 py-0.5 text-right ${toneCls(pnl)}`}>{money(pnl)}</td>
                                </tr>
                              );
                            })}
                          </tbody>
                        </table>
                      </div>
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </div>
    </div>
  );
});
