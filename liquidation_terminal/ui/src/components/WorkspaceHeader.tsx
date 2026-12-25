import React, { useEffect, useMemo, useRef, useState } from "react";
import {
  Activity, ArrowDownRight, ArrowUpRight, ChevronDown, Layers,
  Maximize2, PanelRight, RefreshCw, Search, SlidersHorizontal, ZoomIn,
} from "lucide-react";
import { useShallow } from "zustand/react/shallow";
import { isEngineSnapshotFresh } from "../services/terminalApi";
import { ChartController } from "../charts/LegendChartEngine";
import {
  loadAll, loadDeepTrades, loadFootprintBars, loadIcebergs, loadLiqTape, loadWhaleBookmap, loadWhales, toggleDeltaExecutionSwitch, toggleExecutionSwitch,
} from "../services/wsManager";
import { TerminalState, useTerminalStore } from "../store/terminalStore";
import { ASSET_META, isFxSym } from "../types/terminal";
import { fmtPx, fmtQtyCompact, fmtUsd, formatCandleCountdown } from "../utils/formatters";
import { computeSeparateLiqZScoresWithMode, resolveLiqZConfig } from "../utils/liqZScore";
import { ExecutionHud, useTelemetryClock } from "./ExecutionHud";
import type { BubbleScaleMode } from "../utils/tradeBubbles";

interface Props {
  chartCtrl: React.MutableRefObject<ChartController | null>;
}

const TFS = ["5m", "15m", "30m", "1h", "2h", "4h", "1d"] as const;
const WINS = [
  ["24h", "24 hours"], ["3d", "3 days"], ["5d", "5 days"], ["7d", "7 days"], ["14d", "14 days"],
  ["30d", "1 month"], ["90d", "3 months"], ["180d", "6 months"], ["ytd", "Year to date"], ["1y", "1 year"], ["all", "All history"],
] as const;
const PANES = [
  ["all", "All panes"], ["liqs", "Liquidations"], ["wt", "WaveTrend"], ["oicvd", "OI / CVD"], ["off", "Chart only"],
] as const;
const OVERLAYS = [
  ["showEmaRibbon", "EMA ribbon"], ["showVwap", "VWAP bands"],
  ["showKeyLevels", "Key levels"], ["showProfile", "Liq profile"], ["showSignals", "Signals"],
  ["showSweepTimers", "Sweep timers"], ["showTradeBubbles", "Trade bubbles"],
] as const satisfies ReadonlyArray<readonly [keyof TerminalState, string]>;

function Segmented<T extends string | number>({ label, options, value, onChange, id }: {
  label: string;
  options: ReadonlyArray<readonly [T, string]>;
  value: T;
  onChange: (value: T) => void;
  id?: string;
}) {
  return (
    <div id={id} className="lg-seg" role="group" aria-label={label}>
      {options.map(([key, text]) => (
        <button key={key} type="button" className={`pill-btn ${value === key ? "active" : ""}`}
          aria-pressed={value === key} onClick={() => onChange(key)}>{text}</button>
      ))}
    </div>
  );
}

function Metric({ label, value, detail, tone }: {
  label: string; value: React.ReactNode; detail?: React.ReactNode; tone?: string;
}) {
  return (
    <div className="market-metric">
      <span className="metric-label">{label}</span>
      <strong className={tone}>{value ?? "—"}</strong>
      {detail && <span className="metric-detail">{detail}</span>}
    </div>
  );
}

export function ChromeDisclosure({ className, label, panelClassName, children }: {
  className?: string;
  label: React.ReactNode;
  panelClassName?: string;
  children: () => React.ReactNode;
}) {
  const ref = useRef<HTMLDetailsElement>(null);
  const [open, setOpen] = useState(false);
  useEffect(() => {
    if (!open) return;
    const closeOutside = (event: PointerEvent) => {
      if (ref.current && !ref.current.contains(event.target as Node)) ref.current.open = false;
    };
    document.addEventListener("pointerdown", closeOutside);
    return () => document.removeEventListener("pointerdown", closeOutside);
  }, [open]);
  return <details ref={ref} className={`chrome-disclosure ${className ?? ""}`}
      onToggle={(event) => setOpen(event.currentTarget.open)}
      onBlur={(event) => { if (event.relatedTarget && !event.currentTarget.contains(event.relatedTarget)) event.currentTarget.open = false; }}
      onKeyDown={(event) => {
        if (event.key !== "Escape" || !event.currentTarget.open) return;
        event.stopPropagation();
        event.currentTarget.open = false;
        event.currentTarget.querySelector("summary")?.focus();
      }}>
    <summary className="shell-button">{label}<ChevronDown size={12} aria-hidden="true" /></summary>
    {open && <div className={`chrome-popover ${panelClassName ?? ""}`}>{children()}</div>}
  </details>;
}

const MarketQuote = React.memo(function MarketQuote() {
  const { sym, price, step, decimals, change } = useTerminalStore(useShallow((state) => ({
    sym: state.sym, price: state.livePrice, step: state.data?.priceStep,
    decimals: state.data?.priceDecimals, change: state.liveStats?.pct24h,
  })));
  const fx = isFxSym(sym);
  return <div className="workspace-market">
    <button id="symSelect" className="market-picker shell-button" onClick={() => useTerminalStore.getState().setCommandOpen(true)}
      aria-label={`Change market, current market ${sym}`} title={`${ASSET_META[sym]?.label ?? sym} · ${fx ? "Spot FX" : "Perpetual"}`}>
      <strong>{sym}</strong><ChevronDown size={12} aria-hidden="true" />
    </button>
    <div className="market-quote" aria-label={fx ? "Spot quote" : "Last trade"}>
      <strong id="livePrice">{price == null ? "" : `${fx ? "" : "$"}${fmtPx(price, step, decimals)}`}</strong>
      {Number.isFinite(change) && <span id="livePct24" className={`quote-change ${change < 0 ? "tone-down" : "tone-up"}`}>
        {change >= 0 ? "+" : ""}{change.toFixed(2)}%
      </span>}
    </div>
  </div>;
});

export function WorkspaceHeader() {
  const sym = useTerminalStore((state) => state.sym);
  const { liveEngine, syncing, wsStatus, engineError, engineLastReceivedAt, dryPnlTick } = useTerminalStore(useShallow((s) => ({
    liveEngine: s.liveEngine, syncing: s.syncing, wsStatus: s.wsStatus,
    engineError: s.engineError, engineLastReceivedAt: s.engineLastReceivedAt, dryPnlTick: s.dryPnlTick,
  })));
  const [toggling, setToggling] = useState(false);
  const [deltaToggling, setDeltaToggling] = useState(false);
  const [executionError, setExecutionError] = useState("");
  const now = useTelemetryClock();
  const engineStale = Boolean(
    (liveEngine && !isEngineSnapshotFresh(liveEngine.updated_at, now)) ||
    (engineError && (!engineLastReceivedAt || now - engineLastReceivedAt > 45_000)) ||
    (engineLastReceivedAt > 0 && now - engineLastReceivedAt > 60_000),
  );
  const enabled = Boolean(liveEngine?.execution_enabled);
  const deltaEnabled = Boolean(liveEngine?.delta_execution_enabled);
  const deltaEq = Number(liveEngine?.delta_last_status?.wallet_equity_usd ?? 0);
  const deltaTitle = `Delta Exchange India API · Risk ₹50–₹60/trade (~$0.59–$0.71) · 11 mapped symbols (BTC/ETH/SOL/XRP/XAU/XAG/LINK/AAVE/UNI/LTC/BCH)${deltaEq > 0 ? ` · Wallet $${deltaEq.toFixed(2)}` : ""}`;
  async function changeDeltaMode() {
    if (!deltaEnabled && !window.confirm("Enable LIVE Delta Exchange India API execution (₹50–₹60 risk per trade, 1:3R STEP3)? Choose Cancel to keep Delta in DRY/OFF.")) return;
    setDeltaToggling(true);
    setExecutionError("");
    try {
      await toggleDeltaExecutionSwitch();
    } catch (error) {
      setExecutionError(error instanceof Error ? error.message : "Delta mode update failed");
    } finally {
      setDeltaToggling(false);
    }
  }
  const mt5 = liveEngine?.mt5_status;
  const ready = Boolean(mt5?.account_match && (mt5?.trade_allowed || mt5?.gui_fallback));
  const pnl = liveEngine?.pnl_summary;
  const dryFresh = Boolean(dryPnlTick?.summary && now - Number(dryPnlTick?.ts || 0) < 5_000);
  const drySum = dryFresh ? dryPnlTick!.summary : pnl;
  const pnlRef = drySum || pnl;
  const openPosList = Array.isArray(dryPnlTick?.open_positions) && dryFresh
    ? dryPnlTick!.open_positions!
    : (Array.isArray(liveEngine?.open_positions) ? liveEngine.open_positions : []);
  const mt5FloatFallback = openPosList.reduce((acc: number, p: any) => acc + Number(p?.pnl ?? p?.profit ?? 0), 0);
  const mt5OpenCount = Number(pnlRef?.mt5_open_count ?? mt5?.open_count ?? openPosList.length);
  const mt5Connected = Boolean(pnlRef?.mt5_connected || (mt5?.connected && mt5?.account_match) || openPosList.length > 0);
  const mt5FloatVal = mt5Connected && pnlRef?.mt5_floating_pnl_usd != null
    ? Number(pnlRef.mt5_floating_pnl_usd)
    : (mt5?.floating_profit != null ? Number(mt5.floating_profit) : mt5FloatFallback);
  const mt5ClosedVal = Number(pnlRef?.mt5_closed_pnl_usd ?? mt5?.closed_pnl ?? pnl?.live_closed_pnl_usd ?? 0);
  const mt5EqVal = Number(pnlRef?.mt5_equity_usd ?? mt5?.equity ?? liveEngine?.equity_usd ?? 0);
  const mt5BalVal = Number(pnlRef?.mt5_balance_usd ?? mt5?.balance ?? 0);
  const engFltVal = Number(pnlRef?.mt5_engine_floating_pnl_usd ?? pnl?.live_floating_pnl_usd ?? 0);
  const manFltVal = Number(pnlRef?.mt5_manual_floating_pnl_usd ?? (mt5FloatVal - engFltVal));
  const headerLiveLabel = mt5Connected
    ? (mt5OpenCount > 0 ? "MT5 Float" : "MT5 Closed")
    : "Live P&L";
  const headerLiveVal = mt5Connected
    ? (mt5OpenCount > 0 ? mt5FloatVal : mt5ClosedVal)
    : Number(pnl?.live_total_pnl_usd ?? 0);
  const brokerFresh = !engineStale && mt5?.connected === true && mt5?.account_match === true && liveEngine?.equity_verified === true;
  const headerLiveDot = brokerFresh && mt5Connected && mt5OpenCount > 0;
  const fmtS = (v: number) => `${v < 0 ? "-$" : "+$"}${Math.abs(v).toFixed(2)}`;
  const headerLiveTitle = pnl
    ? (mt5Connected
      ? `${mt5?.company || mt5?.server || "MT5"}${mt5?.login ? ` #${mt5.login}` : ""} · Open Float ${fmtS(mt5FloatVal)} (${mt5OpenCount} running: Auto ${fmtS(engFltVal)} · Manual ${fmtS(manFltVal)}) · Closed Realized ${fmtS(mt5ClosedVal)} · Account Net ${fmtS(mt5ClosedVal + mt5FloatVal)}\nBalance $${mt5BalVal.toFixed(2)} · Equity $${mt5EqVal.toFixed(2)}`
      : `Engine LIVE P&L · Closed $${Number(pnl.live_closed_pnl_usd ?? 0).toFixed(2)} · Floating $${Number(pnl.live_floating_pnl_usd ?? 0).toFixed(2)}`)
    : "Live P&L waiting for engine payload";
  // Dry PnL rides the 1s dry-tick heartbeat so the number is always moving;
  // falls back to the 12s engine payload when the heartbeat is stale.
  const dryVal = Number(drySum?.dry_total_pnl_usd ?? 0);
  const dryAgeS = dryPnlTick?.ts ? Math.max(0, Math.round((now - Number(dryPnlTick.ts)) / 1000)) : null;
  const dryTitle = drySum
    ? `Dry run (enabled narrative assets only) · 1s tick mark-to-market${dryAgeS != null ? ` · last tick ${dryAgeS}s ago` : ""}\nFloating $${Number(drySum?.dry_floating_pnl_usd ?? 0).toFixed(2)} · Closed $${Number(drySum?.dry_closed_pnl_usd ?? 0).toFixed(2)} · Open ${Number(drySum?.dry_open ?? 0)} / Pending ${Number(drySum?.dry_pending ?? 0)}`
    : "Dry run PnL waiting for engine payload";
  const slMon = liveEngine?.sl_monitor;
  const readOnly = liveEngine?.execution_control_available === false;
  const engineLabel = readOnly ? "Read-only" : engineStale ? (enabled ? "Armed · status stale" : "Engine offline") : !liveEngine ? "Engine status pending" : enabled ? (ready ? (slMon?.active ? "MT5 execution on · Bid-SL" : mt5?.gui_fallback ? "MT5 execution on · GUI F9" : "MT5 execution on") : "MT5 armed") : "Dry run";
  const engineTone = !liveEngine ? "" : enabled && ready && !engineStale ? "tone-up" : "tone-warm";
  const engineBtnTitle = enabled
    ? `${mt5?.reason || engineLabel} · Bid-SL Watcher: ${slMon?.active ? `${slMon?.interval_ms ?? 500}ms continuous (${slMon?.tracked_positions ?? 0} tracked, ${slMon?.hits_closed ?? 0} closed)` : "standby"}`
    : "Dry run · log only";
  const connected = wsStatus === "WS LIVE" || wsStatus === "MT5+FX LIVE";

  async function changeExecutionMode() {
    if (!enabled && !window.confirm("Enable LIVE MT5 execution? The engine may place real orders when its account and trading interlocks pass. Choose Cancel to stay in dry run.")) return;
    setToggling(true);
    setExecutionError("");
    try {
      await toggleExecutionSwitch();
    } catch (error) {
      setExecutionError(error instanceof Error ? error.message : "Execution mode update failed");
    } finally {
      setToggling(false);
    }
  }

  return (
    <header className="workspace-header">
      <div className="workspace-context">
        <div className="workspace-brand">
          <i className="brand-mark"><Activity size={16} aria-hidden="true" /></i>
          <div><strong>DeepCharts</strong><span className="brand-sub">Liquidation Terminal</span></div>
        </div>
        <MarketQuote />
      </div>
      <button id="cmdKBtn" className="workspace-search shell-button" aria-label="Search markets or commands" title="Search (Ctrl+K)" onClick={() => useTerminalStore.getState().setCommandOpen(true)}>
        <Search size={14} aria-hidden="true" /><span>Search markets or commands</span><kbd>Ctrl K</kbd>
      </button>
      <div className="workspace-actions">
        <span id="wsBadge" className={`connection-badge ${connected ? "tone-up" : "tone-warm"}`}>
          <i aria-hidden="true" />{wsStatus}
        </span>
        <button id="topPnlBadge" className="shell-button pnl-button" title={brokerFresh ? headerLiveTitle : "Verified MT5 snapshot unavailable"} onClick={() => useTerminalStore.getState().setDrawer(true, "live")}>
          <span>{pnl && brokerFresh ? headerLiveLabel : "MT5"}</span>
          {pnl && brokerFresh && <strong className={headerLiveVal < 0 ? "tone-down" : "tone-up"}>
            {headerLiveDot && <i className="pnl-live-dot" aria-hidden="true" />}
            {fmtS(headerLiveVal)}
          </strong>}
          {drySum && <>
            <span className="pnl-sep" aria-hidden="true">|</span>
            <span>{dryFresh ? "Dry · LIVE" : "Dry"}</span>
            <strong className={dryVal < 0 ? "tone-down" : "tone-up"} title={dryTitle}>
              {dryFresh && <i className="pnl-live-dot" aria-hidden="true" />}
              {fmtS(dryVal)}
            </strong>
          </>}
        </button>
        <button id="engineSwitchBtn" className={`shell-button execution-button ${engineTone}`} role="switch"
          aria-checked={enabled} aria-label={`MT5 auto execution · ${engineLabel}`} disabled={readOnly || !liveEngine || toggling || (engineStale && !enabled)}
          title={engineBtnTitle} onClick={changeExecutionMode}>
          <i aria-hidden="true" />{toggling ? "Updating" : readOnly ? "Read-only" : engineStale ? (enabled ? "Armed · stale" : "Offline") : !liveEngine ? "Pending" : enabled ? (ready ? "Exec On" : "Armed") : "Dry"}
        </button>
        <button id="deltaSwitchBtn" className={`shell-button execution-button ${deltaEnabled ? "tone-up" : ""}`} role="switch"
          aria-checked={deltaEnabled} aria-label={`Delta Exchange India API · ${deltaEnabled ? "ON" : "OFF"} · Rs 50-60 risk`}
          disabled={readOnly || !liveEngine || deltaToggling} title={deltaTitle} onClick={changeDeltaMode}>
          <i aria-hidden="true" />{deltaToggling ? "Delta…" : deltaEnabled ? "Delta ON" : "Delta ₹50-60"}
        </button>
        <button id="refreshBtn" className="shell-button icon-button" title="Sync workspace" aria-label="Sync workspace"
          disabled={syncing} onClick={() => void loadAll(true)}>
          <RefreshCw size={14} aria-hidden="true" className={syncing ? "animate-spin" : ""} />
        </button>
        {engineStale && <span className="execution-error" role="status" title={engineError || "Engine status has not refreshed in 60 seconds"}>Engine status stale</span>}
        {executionError && <span className="execution-error" role="alert">{executionError}</span>}
      </div>
    </header>
  );
}

export function TopCardsDock() {
  const sym = useTerminalStore((state) => state.sym);
  const liveEngine = useTerminalStore((state) => state.liveEngine);
  return (
    <div className="top-cards-dock" aria-label="Top status and market metric cards">
      <ExecutionHud engine={liveEngine} sym={sym} />
      <MarketOverview />
    </div>
  );
}

export function MarketOverview() {
  const s = useTerminalStore(useShallow((state) => ({
    sym: state.sym, tf: state.tf, data: state.data, livePrice: state.livePrice, liveStats: state.liveStats,
    liveDelta: state.liveDelta, domSnapshot: state.domSnapshot, lastFundingRatePct: state.lastFundingRatePct,
    nextFundingMs: state.nextFundingMs, fxMacro: state.quantData?.fxMacro,
    hoverIdx: state.hoverIdx, replayBarIdx: state.replayBarIdx, liqZMode: state.liqZMode,
    selectedTradeWatch: state.selectedTradeWatch, selectedTradeSpikeId: state.selectedTradeSpikeId,
    tradeSpikeSignals: state.tradeSpikeSignals,
  })));
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    const id = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(id);
  }, []);
  const fx = isFxSym(s.sym);
  const meta = ASSET_META[s.sym];
  const change = s.liveStats?.pct24h;
  const hasChange = Number.isFinite(change);
  const ChangeIcon = change < 0 ? ArrowDownRight : ArrowUpRight;
  const carry = s.fxMacro?.supported ? s.fxMacro.policyDiffPct : null;
  const funding = fx ? carry : s.lastFundingRatePct;
  const nextFunding = Math.max(0, Math.ceil((s.nextFundingMs - now) / 1000));
  const fundingClock = nextFunding ? [Math.floor(nextFunding / 3600), Math.floor(nextFunding / 60) % 60, nextFunding % 60]
    .map((part) => String(part).padStart(2, "0")).join(":") : null;
  const overview = s.data?.overview;
  const stats = s.data?.behaviorStats;
  const showUsd = (value: number | null | undefined) => Number.isFinite(value) ? fmtUsd(value as number) : null;

  // Separate Long and Short Liquidation Z-Scores against each side's own trailing
  // history using the active per-asset Z-score mode (default 3d un-winsorized W=288).
  const zModeSpec = resolveLiqZConfig(s.liqZMode);
  const sepLiqMeta = useMemo(() => {
    const candles = s.data?.candles;
    if (!candles || candles.length < 2) return null;
    let targetIdx = candles.length >= 2 ? candles.length - 2 : candles.length - 1;
    let srcTag = candles.length >= 2 ? "Cls" : "Bar";
    if (s.hoverIdx >= 0 && s.hoverIdx < candles.length) {
      targetIdx = s.hoverIdx;
      srcTag = "Hov";
    } else if (s.replayBarIdx >= 0 && s.replayBarIdx < candles.length) {
      targetIdx = s.replayBarIdx;
      srcTag = "Rep";
    } else if (s.selectedTradeWatch?.sym === s.sym) {
      const wi = candles.findIndex((c: any) => c.time === s.selectedTradeWatch!.spikeAt);
      if (wi >= 0) {
        targetIdx = wi;
        srcTag = "Spk";
      }
    } else if (s.selectedTradeSpikeId) {
      const sig = s.tradeSpikeSignals.find((r) => r.id === s.selectedTradeSpikeId && r.sym === s.sym);
      const si = sig ? candles.findIndex((c: any) => c.time === sig.spikeAt) : -1;
      if (si >= 0) {
        targetIdx = si;
        srcTag = "Spk";
      }
    }
    const res = computeSeparateLiqZScoresWithMode(candles, targetIdx, s.liqZMode);
    if (!res) return null;
    const tSec = Number(candles[targetIdx]?.time || 0);
    const hhmm = tSec > 0 ? new Date(tSec * 1000).toISOString().slice(11, 16) : "";
    return { ...res, srcTag, hhmm };
  }, [s.data, s.hoverIdx, s.replayBarIdx, s.liqZMode, s.selectedTradeWatch, s.selectedTradeSpikeId, s.tradeSpikeSignals, s.sym]);
  const sepLiqZ = sepLiqMeta;
  const fmtZ = (z: number) => `${z >= 0 ? "+" : ""}${Math.abs(z) >= 10 ? z.toFixed(1) : z.toFixed(2)}σ`;
  const zSideTone = (z: number, side: "long" | "short") =>
    z > 2 ? (side === "long" ? "tone-up" : "tone-down") : z >= 1 ? "tone-warm" : "muted";

  return (
    <section className="market-overview" aria-label="Market overview">
      <div className="market-identity">
        <button className="market-picker" onClick={() => useTerminalStore.getState().setCommandOpen(true)} aria-label={`Switch market from ${s.sym}`}>
          <span className="market-monogram" aria-hidden="true">{s.sym.slice(0, 1)}</span>
          <span><strong>{s.sym}{fx ? "" : "/USDT"}</strong><small>{meta?.label || s.sym} · {fx ? "Spot FX" : "Perpetual"}</small></span>
          <ChevronDown size={14} className="muted" />
        </button>
        <div className="market-identity-quote">
          <strong>{s.livePrice == null ? "—" : `${fx ? "" : "$"}${fmtPx(s.livePrice, s.data?.priceStep, s.data?.priceDecimals)}`}</strong>
          <span className={`quote-change ${hasChange ? change < 0 ? "tone-down" : "tone-up" : "muted"}`}>
            {hasChange ? <><ChangeIcon size={12} />{change >= 0 ? "+" : ""}{change.toFixed(2)}%</> : "—"}
          </span>
        </div>
      </div>
      <div id="kpiRibbon" className="market-metrics">
        <Metric label="24h Vol" value={showUsd(s.liveStats?.vol24hUsd)} detail={s.domSnapshot ? `Spr ${s.domSnapshot.spreadBps}bps` : undefined} />
        <Metric label="Open Int" value={showUsd(s.liveStats?.liveOiUsd)} detail={s.domSnapshot ? `Skew ${s.domSnapshot.imbalancePct}%` : undefined} />
        <Metric label="Long Liq Est" value={showUsd(overview?.longs)} tone="tone-down" detail={sepLiqZ ? `Z ${fmtZ(sepLiqZ.long.z)}${stats ? ` · ${stats.by_side?.long?.active ?? 0} lvls` : ""}` : stats ? `${stats.by_side?.long?.active ?? 0} lvls` : undefined} />
        <Metric label="Short Liq Est" value={showUsd(overview?.shorts)} tone="tone-up" detail={sepLiqZ ? `Z ${fmtZ(sepLiqZ.short.z)}${stats ? ` · ${stats.by_side?.short?.active ?? 0} lvls` : ""}` : stats ? `${stats.by_side?.short?.active ?? 0} lvls` : undefined} />
        <Metric
          label="Liq Z (L/S)"
          value={sepLiqZ == null ? null : (
            <span style={{ fontSize: "0.84em" }}>
              <span className={zSideTone(sepLiqZ.long.z, "long")}>L {fmtZ(sepLiqZ.long.z)}</span>
              <span className="muted"> / </span>
              <span className={zSideTone(sepLiqZ.short.z, "short")}>S {fmtZ(sepLiqZ.short.z)}</span>
            </span>
          )}
          detail={sepLiqMeta == null ? undefined : `${sepLiqMeta.srcTag}${sepLiqMeta.hhmm ? ` ${sepLiqMeta.hhmm}` : ""} ${zModeSpec.badgeLabel === `L${sepLiqMeta.long.window}` ? zModeSpec.badgeLabel : `${zModeSpec.badgeLabel}(${sepLiqMeta.long.window})`} · ${fmtUsd(sepLiqMeta.long.cur)} / ${fmtUsd(sepLiqMeta.short.cur)}`}
        />
        <Metric label={fx ? "FX Carry" : "Funding"} value={funding == null ? null : `${funding >= 0 ? "+" : ""}${Number(funding).toFixed(fx ? 2 : 4)}%`}
          detail={fx ? (s.fxMacro?.carryToVol == null ? undefined : `${s.fxMacro.carryToVol.toFixed(2)}σ carry`) : fundingClock ? `In ${fundingClock}` : undefined} />
        <Metric label={s.livePrice == null ? "Candle" : "Live Delta"} value={s.livePrice == null ? null : `${s.liveDelta >= 0 ? "+" : ""}${fmtQtyCompact(s.liveDelta)}`}
          tone={s.liveDelta < 0 ? "tone-down" : "tone-up"} detail={<span id="headerCandleCountdown">Close {formatCandleCountdown(s.tf, now)}</span>} />
      </div>
    </section>
  );
}

function ChartStatistics() {
  const { data, study } = useTerminalStore(useShallow((state) => ({ data: state.data, study: state.sigData?.study?.fin })));
  const stats = data?.behaviorStats;
  const pct = (value: number | undefined) => Number.isFinite(value) ? `${value}%` : "—";
  return (
    <details className="chart-statistics">
      <summary>Chart statistics</summary>
      <dl>
        <dt>Largest liquidation estimate</dt><dd>{data?.overview ? fmtUsd(data.overview.largestLevel) : "—"}</dd>
        <dt>Heatmap rows</dt><dd>{data?.rows ?? "—"}</dd>
        <dt>Per-bar volatility</dt><dd>{pct(data?.volatility?.sigma_bar_pct)}</dd>
        <dt>Wall hit rate</dt><dd>{pct(stats?.hit_rate_pct)}</dd>
        <dt>Reversal / cascade rate</dt><dd>{pct(stats?.reversal_rate_pct)} / {pct(stats?.cascade_rate_pct)}</dd>
        <dt>Median time to hit</dt><dd>{stats?.median_hours_to_hit == null ? "—" : `${stats.median_hours_to_hit}h`}</dd>
        <dt>FIN signals / 12-bar win rate</dt><dd>{study?.count ?? "—"} / {pct(study?.win12Pct)}</dd>
        <dt>Open interest coverage</dt><dd>{pct(data?.oiCoveragePct)}</dd>
      </dl>
    </details>
  );
}

export const ChartToolbar = React.memo(function ChartToolbar({ chartCtrl, onShowFlow }: Props & {
  onShowFlow: () => void;
}) {
  const s = useTerminalStore(useShallow((state) => ({
    tf: state.tf, win: state.win, model: state.model, mode: state.mode, lens: state.lens, sensitivity: state.sensitivity,
    heatPalette: state.heatPalette, chartTheme: state.chartTheme, chartLabels: state.chartLabels, chartType: state.chartType, subMode: state.subMode, zenMode: state.zenMode,
    showFpDrawer: state.showFpDrawer, fpClusterMode: state.fpClusterMode, fpTickMult: state.fpTickMult,
    fpShowVa: state.fpShowVa, fpShowImb: state.fpShowImb, fpShowFooterStats: state.fpShowFooterStats,
    globalMinUsd: state.globalMinUsd, linkThresholds: state.linkThresholds,
    showEmaRibbon: state.showEmaRibbon, showVwap: state.showVwap, showGex: state.showGex,
    showKeyLevels: state.showKeyLevels, showProfile: state.showProfile, showSignals: state.showSignals,
    showIcebergs: state.showIcebergs, showWhaleOrders: state.showWhaleOrders, showSweepTimers: state.showSweepTimers,
    showTradeBubbles: state.showTradeBubbles, bubbleScaleMode: state.bubbleScaleMode, bubbleMinUsd: state.bubbleMinUsd,
    bookmapMinUsd: state.bookmapMinUsd,
  })));
  const settingsRef = useRef<HTMLDetailsElement>(null);
  const [settingsOpen, setSettingsOpen] = useState(false);
  useEffect(() => {
    if (!settingsOpen) return;
    const closeOutside = (event: PointerEvent) => {
      if (settingsRef.current && !settingsRef.current.contains(event.target as Node)) settingsRef.current.open = false;
    };
    document.addEventListener("pointerdown", closeOutside);
    return () => document.removeEventListener("pointerdown", closeOutside);
  }, [settingsOpen]);
  const chart = useTerminalStore.getState();
  const setChartType = (mode: TerminalState["chartType"]) => {
    chart.setChartType(mode);
    if (mode === "footprint" || mode === "fp_liq") void loadFootprintBars();
    if (mode === "bookmap") void loadWhaleBookmap();
  };
  const refreshFilters = () => {
    void loadLiqTape();
    void loadIcebergs();
    void loadDeepTrades();
    void loadWhales();
    void loadWhaleBookmap(true);
  };

  return (
    <div className="chart-toolbar">
      <div className="chart-toolbar-main">
        <div className="chart-primary-controls">
          <Segmented id="tfGrp" label="Timeframe" options={TFS.map((tf) => [tf, tf] as const)} value={s.tf} onChange={chart.setTf} />
          <Segmented id="chartTypeGrp" label="Chart type" options={[[ "candles", "Candles" ], [ "footprint", "Footprint" ], [ "fp_liq", "FP + Liq" ], [ "bookmap", "Bookmap" ]]}
            value={s.chartType} onChange={setChartType} />
        </div>
      </div>
      <div className="chart-actions">
        <button className="shell-button mobile-flow-button" onClick={onShowFlow}><PanelRight size={15} aria-hidden="true" /><span>Order flow</span></button>
        <button id="zenBtn" className="shell-button icon-button" title={s.zenMode ? "Exit focus mode (Z)" : "Focus chart (Z)"}
          aria-label={s.zenMode ? "Exit focus mode" : "Focus chart"} aria-pressed={s.zenMode} onClick={() => chart.toggleFlag("zenMode")}>
          <Maximize2 size={15} />
        </button>
        <ChromeDisclosure className="overlay-disclosure" label={<><Layers size={13} aria-hidden="true" /><span>Overlays</span></>}>{() => <>
            <div className="settings-heading">Overlays</div>
            <div className="settings-toggles">
              {OVERLAYS.map(([key, title]) => <label key={key}><input type="checkbox" id={key === "showTradeBubbles" ? "tradeBubblesBtn" : undefined} checked={s[key]} onChange={() => chart.toggleFlag(key)} />{title}</label>)}
              <label><input id="gexToggleBtn" type="checkbox" checked={s.showGex} onChange={() => chart.toggleFlag("showGex")} />GEX levels</label>
              <label><input id="iceBtn" type="checkbox" checked={s.showIcebergs} onChange={() => chart.toggleFlag("showIcebergs")} />Icebergs</label>
              <label><input id="whalesToggleBtn" type="checkbox" checked={s.showWhaleOrders} onChange={() => chart.toggleFlag("showWhaleOrders")} />Whale orders</label>
              <label><input id="fpDrawerBtn" type="checkbox" checked={s.showFpDrawer} onChange={() => chart.toggleFlag("showFpDrawer")} />Footprint ladder</label>
              <label><input id="linkThreshBtn" type="checkbox" checked={s.linkThresholds} onChange={() => {
                const next = !s.linkThresholds;
                try { localStorage.setItem("linkThresholds", next ? "1" : "0"); } catch {}
                chart.setFilterState({ linkThresholds: next });
                if (next) { chart.setUnifiedThreshold(s.globalMinUsd, "global"); refreshFilters(); }
              }} />Link thresholds</label>
              {(s.chartType === "footprint" || s.chartType === "fp_liq") && <>
                <label><input type="checkbox" checked={s.fpShowVa} onChange={() => chart.toggleFlag("fpShowVa")} />70% value area</label>
                <label><input type="checkbox" checked={s.fpShowImb} onChange={() => chart.toggleFlag("fpShowImb")} />300% imbalance</label>
                <label><input type="checkbox" checked={s.fpShowFooterStats} onChange={() => chart.toggleFlag("fpShowFooterStats")} />Footprint matrix</label>
              </>}
            </div>
          {(s.chartType === "bookmap" || s.showWhaleOrders) && (
            <div className="inline-flex shrink-0 items-center gap-1 ml-1 px-1.5 py-0.5 rounded-md bg-[#090d16]/90 border border-sky-400/20 text-[10.5px] font-mono whitespace-nowrap">
              <span className="text-[#8b94a8] font-sans">Walls</span>
              <select
                id="toolbarWallMinSel"
                aria-label="Minimum whale wall size"
                value={s.bookmapMinUsd}
                onChange={(e) => {
                  const val = Number(e.target.value);
                  try { localStorage.setItem("bookmapMinUsd", String(val)); } catch {}
                  chart.setFilterState({ bookmapMinUsd: val, ...(chart.linkThresholds ? { whalesMinUsd: val } : {}) });
                  window.setTimeout(() => void loadWhaleBookmap(true), 10);
                }}
                className="h-6 px-1.5 rounded bg-[#060913] border border-teal-400/35 text-[#eef4ff] leading-none"
              >
                {[25_000, 50_000, 100_000, 250_000, 500_000, 1_000_000, 2_000_000, 5_000_000].map((v) => (
                  <option key={v} value={v}>&ge; {fmtUsd(v)}</option>
                ))}
              </select>
            </div>
          )}
        </>}</ChromeDisclosure>
        <label className="chart-window shell-button"><span>Win</span><select aria-label="History window" id="winGrp" value={s.win} onChange={(e) => chart.setWin(e.target.value)}>{WINS.map(([value, label]) => <option value={value} key={value}>{label}</option>)}</select></label>
        <button id="autoScaleBtn" className="shell-button chart-fit" onClick={() => chartCtrl.current?.resetAllScales(true)} aria-label="Fit chart"><Layers size={14} aria-hidden="true" /><span>Fit</span></button>
        <details ref={settingsRef} className="chart-settings" onToggle={(event) => setSettingsOpen(event.currentTarget.open)} onBlur={(event) => {
          if (event.relatedTarget && !event.currentTarget.contains(event.relatedTarget)) event.currentTarget.open = false;
        }} onKeyDown={(event) => {
          if (event.key !== "Escape" || !event.currentTarget.open) return;
          event.stopPropagation();
          event.currentTarget.open = false;
          event.currentTarget.querySelector("summary")?.focus();
        }}>
          <summary className="shell-button"><SlidersHorizontal size={15} /><span>Settings</span></summary>
          <div className="settings-popover">
            <div className="settings-heading">Chart settings</div>
            <div className="settings-grid">
              <label>Liquidation model<select id="modGrp" value={s.model} onChange={(e) => chart.setModel(Number(e.target.value))}>{[1, 2, 3].map((model) => <option value={model} key={model}>Model {model}</option>)}</select></label>
              <label>Market scope<select id="modeGrp" value={s.mode} onChange={(e) => chart.setMode(e.target.value as TerminalState["mode"])}><option value="coin">Coin · all venues</option><option value="pair">Pair</option></select></label>
              <label>Liquidation view<select id="lensGrp" value={s.lens} onChange={(e) => chart.setLens(e.target.value as TerminalState["lens"])}><option value="both">Walls + heatmap</option><option value="walls">Walls</option><option value="heat">Heatmap</option><option value="bands">Bands</option></select></label>
              <label>Sensitivity<select id="sensGrp" value={s.sensitivity} onChange={(e) => chart.setSens(e.target.value as TerminalState["sensitivity"])}><option value="low">Low</option><option value="med">Medium</option><option value="high">High</option></select></label>
              <label>Heatmap palette<select id="heatPaletteBtn" value={s.heatPalette} onChange={(e) => chart.setHeatPalette(e.target.value as TerminalState["heatPalette"])}><option value="legend">CoinGlass Legend</option><option value="deepcharts">DeepCharts</option><option value="neon">Neon</option><option value="classic">Classic</option></select></label>
              <label>Color theme<select id="chartThemeGrp" value={s.chartTheme} onChange={(e) => chart.setChartTheme(e.target.value as TerminalState["chartTheme"])}><option value="obsidian">Obsidian Pro</option><option value="legend">Legend Electric</option><option value="emerald">Emerald Slate</option></select></label>
              <label>Chart labels<select value={s.chartLabels} onChange={(e) => chart.setChartLabels(e.target.value as TerminalState["chartLabels"])}><option value="compact">Compact</option><option value="detailed">Detailed</option></select></label>
              <label>Indicator panes<select id="subBtn" value={s.subMode} onChange={(e) => chart.setSubMode(e.target.value as TerminalState["subMode"])}>{PANES.map(([value, label]) => <option value={value} key={value}>{label}</option>)}</select></label>
              <label>Global minimum<select id="globalThreshSel" value={s.globalMinUsd} onChange={(e) => { chart.setUnifiedThreshold(Number(e.target.value), "global"); refreshFilters(); }}>
                <option value={0}>All notionals</option>{[10000, 25000, 50000, 100000, 250000, 500000, 1000000, 2000000, 5000000].map((usd) => <option key={usd} value={usd}>{fmtUsd(usd)}+</option>)}
              </select></label>
              <label>Bubble scaling<select id="bubbleScaleSel" value={s.bubbleScaleMode} onChange={(e) => chart.setFilterState({ bubbleScaleMode: e.target.value as BubbleScaleMode })}>
                <option value="sqrt">Area ~ USD (√)</option>
                <option value="linear">High contrast (Linear)</option>
                <option value="log">Balanced (Log)</option>
              </select></label>
              <label>Bubble filter<select id="bubbleMinSel" value={s.bubbleMinUsd} onChange={(e) => { chart.setFilterState({ bubbleMinUsd: Number(e.target.value) }); void loadDeepTrades(); }}>
                <option value={0}>Auto (adaptive)</option>
                {[15000, 25000, 50000, 100000, 250000, 500000, 1000000, 2000000].map((usd) => <option key={usd} value={usd}>&ge; {fmtUsd(usd)}</option>)}
              </select></label>
              {(s.chartType === "footprint" || s.chartType === "fp_liq") && <>
                <label>Footprint cluster<select id="fpClusterModeGrp" value={s.fpClusterMode} onChange={(e) => chart.setFpClusterMode(e.target.value as TerminalState["fpClusterMode"])}><option value="bid_ask">Bid × ask</option><option value="delta_profile">Delta profile</option><option value="vol_delta">Volume + delta</option><option value="heat_ladder">Heat ladder</option></select></label>
                <label>Footprint tick<select id="fpTickMultGrp" value={s.fpTickMult} onChange={(e) => { chart.setFpTickMult(Number(e.target.value) as TerminalState["fpTickMult"]); void loadFootprintBars(); }}>{[0, 0.5, 1, 2, 5, 10].map((tick) => <option key={tick} value={tick}>{tick ? `${tick}×` : "Auto"}</option>)}</select></label>
              </>}
            </div>
            {settingsOpen && <ChartStatistics />}
            <div className="settings-footer">
              <button id="saveLayoutBtn" className="shell-button" onClick={(event) => {
                useTerminalStore.getState().saveLayout();
                const btn = event.currentTarget as HTMLButtonElement;
                const orig = btn.textContent;
                btn.textContent = "✓ Saved";
                window.setTimeout(() => { btn.textContent = orig; }, 1400);
              }} title="Persist current settings layout to localStorage"><SlidersHorizontal size={14} /> Save layout</button>
              <button id="zoomFpBtn" className="shell-button" onClick={(event) => {
                setChartType("footprint");
                if (!s.zenMode) chart.toggleFlag("zenMode");
                if (s.showFpDrawer) chart.toggleFlag("showFpDrawer");
                chart.setSubMode("off");
                event.currentTarget.closest("details")?.removeAttribute("open");
              }}><ZoomIn size={14} /> Focus footprint</button>
            </div>
          </div>
        </details>
      </div>
    </div>
  );
});
