import React, { useState } from "react";
import { Activity, Bell, BellOff, ChevronRight, Clock3, Gauge, HelpCircle, Layers, Volume2 } from "lucide-react";
import { useShallow } from "zustand/react/shallow";
import { ensureAudioCtx, playBosSignalChime } from "../services/audioAlerts";
import { runDryEngineAction } from "../services/wsManager";
import { useTerminalStore } from "../store/terminalStore";
import { ActiveBosWatch, FpSignal, isFxSym } from "../types/terminal";
import { LiquidationSpike, POLARITY_LABEL, SPIKE_BAR_SECONDS, SPIKE_SOURCES, TradeSpikeSignal, spikePolarity } from "../utils/liquidationSpikeSignal";
import { computeLiqZNeg } from "../utils/liqZScore";
import { fmtPx, fmtUsd } from "../utils/formatters";
import { strategyFamilyKey } from "../utils/strategyPerf";

const utcTime = new Intl.DateTimeFormat("en-GB", {
  timeZone: "UTC", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit",
});
function formatUtc(seconds: number) {
  return `${utcTime.format(seconds * 1000)} UTC`;
}

function bosModeLabel(setupMode?: string): string {
  if (setupMode === "OFB_DON48_1H") return "1H OFB";
  if (setupMode === "TREND_LIQ_1H") return "1H LIQ BOS";
  if (setupMode === "COUNTER_1H") return "1H COUNTER";
  if (setupMode === "LQR_RECLAIM_15M" || setupMode === "RECLAIM") return "15M RECLAIM";
  if (setupMode === "TREND_SQZ_15M") return "15M SQZ";
  if (setupMode === "TREND_PB_15M") return "15M PB";
  return "15M TREND";
}

function stopPctText(entry?: number, stop?: number): string {
  const e = Number(entry || 0);
  const s = Number(stop || 0);
  if (e <= 0 || s <= 0) return "";
  return `${((Math.abs(e - s) / e) * 100).toFixed(2)}%`;
}

// ---- Running dry PnL per signal card -----------------------------------------
// Every card carries a live PnL chip ticked by the 1s dry-tick heartbeat:
//  · staged dry trade matched (sym+side+entry) -> its server-ticked mark-to-market
//  · otherwise a virtual mark-to-market at the desk's $6.00 max-risk convention
//  · cards without an actionable entry (spike watches/logs, armed sleeves) show the
//    live dry mark so every card still visibly moves with the market.
const VIRT_RISK_USD = 6.0;
const normCardSym = (s: string) => (s || "").toUpperCase().replace(/\.PI$/i, "").replace(/USDT$/, "");

type CardPnl = { usd: number | null; r: number | null; mark: number | null; src: "trade" | "virtual" | "mark" | null; status?: string };

function pickDryTradeFor(trades: any[] | undefined, cardSym: string, side: string, entry: number): any | null {
  if (!trades?.length) return null;
  const ns = normCardSym(cardSym);
  const wantLong = side === "buy" || side === "long";
  let best: any = null;
  let bestDiff = Infinity;
  for (const tr of trades) {
    if (normCardSym(String(tr.sym || "")) !== ns) continue;
    const trLong = tr.side === "buy" || tr.side === "long";
    if (trLong !== wantLong) continue;
    const e = Number(tr.entry_price || 0);
    if (!(e > 0)) continue;
    const diff = entry > 0 ? Math.abs(e - entry) / entry : 0;
    if (diff <= 0.006 && diff < bestDiff) {
      best = tr;
      bestDiff = diff;
    }
  }
  return best;
}

function SigPnlChip({ pnl }: { pnl: CardPnl }) {
  if (pnl.src === "trade" && pnl.status === "DRY_PENDING") {
    return (
      <span className="sig-pnl-chip is-wait" title="Staged dry limit pending — live mark ticks every second">
        PENDING {fmtPx(pnl.mark || 0)}<i className="sig-pnl-dot" aria-hidden="true" />
      </span>
    );
  }
  if (pnl.src === "mark" || pnl.usd == null || pnl.r == null) {
    if (pnl.mark != null && pnl.mark > 0) {
      return (
        <span className="sig-pnl-chip is-live" title="Live dry mark — ticks every second (stage with + Paper to start tracking PnL)">
          MKT {fmtPx(pnl.mark)}<i className="sig-pnl-dot" aria-hidden="true" />
        </span>
      );
    }
    return <span className="sig-pnl-chip is-idle" title="Dry PnL feed unavailable for this market">PNL —</span>;
  }
  const pos = pnl.usd >= 0;
  return (
    <span
      className={`sig-pnl-chip ${pos ? "is-pos" : "is-neg"}`}
      title={pnl.src === "trade"
        ? "Running PnL of the matched staged dry trade — marked to market every second"
        : `Virtual dry mark-to-market at $${VIRT_RISK_USD.toFixed(2)} desk risk — stage with + Paper to track for real`}
    >
      {pnl.src === "trade" ? "DRY" : "SIM"} {pos ? "+$" : "-$"}{Math.abs(pnl.usd).toFixed(2)} · {pos ? "+" : ""}{pnl.r.toFixed(2)}R
      <i className="sig-pnl-dot" aria-hidden="true" />
    </span>
  );
}

export const TradeSignalsPanel = React.memo(function TradeSignalsPanel({
  onInspect,
  onInspectWatch,
  onInspectBosWatch,
  onInspectBosSignal,
}: {
  onInspect: (signal: TradeSpikeSignal) => void;
  onInspectWatch?: (watch: LiquidationSpike) => void;
  onInspectBosWatch: (watch: ActiveBosWatch) => void;
  onInspectBosSignal: (sig: FpSignal) => void;
}) {
  const {
    sym, signals, watches, coverage, sound, setSound, replay,
    sigData, bosRadar, strategySleeves, dryPnlTick, mutedStrategies, data,
  } = useTerminalStore(useShallow((s) => ({
    sym: s.sym,
    signals: s.tradeSpikeSignals,
    watches: s.tradeSpikeWatches,
    coverage: s.tradeSpikeCoverage,
    sound: s.tradeSpikeSound,
    setSound: s.setTradeSpikeSound,
    replay: s.replayBarIdx >= 0,
    sigData: s.sigData,
    bosRadar: s.bosRadar,
    strategySleeves: s.strategySleeves,
    dryPnlTick: s.dryPnlTick,
    mutedStrategies: s.mutedStrategies,
    data: s.data,
  })));

  const [marketOnly, setMarketOnly] = useState(false);
  const [setupTab, setSetupTab] = useState<"all" | "bos" | "spikes" | "sleeves">("all");
  const [sleeveView, setSleeveView] = useState<"signals" | "baskets" | "gates">("signals");
  const [sideFilter, setSideFilter] = useState<"all" | "buy" | "sell">("all");
  const [spikeWindow, setSpikeWindow] = useState<"24h" | "7d">("24h");
  const [stagedKeys, setStagedKeys] = useState<Record<string, "busy" | "ok" | "err">>({});
  const [showRules, setShowRules] = useState(false);

  const stagePaperFromCard = async (
    e: React.MouseEvent,
    key: string,
    payload: { sym: string; tf: string; side: string; entry: number; sl: number; tp: number; setup_type: string; order_type?: string },
  ) => {
    e.stopPropagation();
    if (stagedKeys[key] === "busy") return;
    setStagedKeys((prev) => ({ ...prev, [key]: "busy" }));
    try {
      await runDryEngineAction({ action: "stage_paper", ...payload });
      setStagedKeys((prev) => ({ ...prev, [key]: "ok" }));
    } catch {
      setStagedKeys((prev) => ({ ...prev, [key]: "err" }));
    }
  };

  const SoundIcon = sound ? Bell : BellOff;
  const fxOnlySelected = marketOnly && isFxSym(sym);

  // ---- Merge live setups across sigData + bosRadar (97-market KISS scanner removed) ----
  const minLiqUsd = 15000;
  const allWatches: (ActiveBosWatch & { sym: string })[] = [];
  const seenWatch = new Set<string>();
  const addWatch = (w: ActiveBosWatch) => {
    if (w.t === "krj") return; // KISS setups removed — BOS / LQR / OFB only
    const isNonLiq = w.t === "ofb";
    if (w.grade !== "A+" && w.grade !== "A") return;
    if (!isNonLiq && Number(w.liqUsd || 0) < minLiqUsd) return;
    const symbol = w.sym || sym;
    const tfKey = w.tf || (w.setupMode === "OFB_DON48_1H" || w.setupMode === "TREND_LIQ_1H" ? "1h" : "15m");
    const wType = w.t || "lqb";
    const key = `${wType}:${symbol}:${tfKey}:${w.spikeTs}:${w.side}`;
    if (seenWatch.has(key)) return;
    seenWatch.add(key);
    allWatches.push({ ...w, t: wType, sym: symbol });
  };
  for (const w of sigData?.activeBosWatches || []) addWatch(w);
  for (const w of bosRadar?.watches || []) addWatch({ ...w, sym: w.sym || sym });
  allWatches.sort(
    (a, b) =>
      (a.grade === "A+" ? 0 : 1) - (b.grade === "A+" ? 0 : 1)
      || (a.formingBreaksWatch ? 0 : 1) - (b.formingBreaksWatch ? 0 : 1)
      || Number(b.spikeTs || 0) - Number(a.spikeTs || 0),
  );

  const allConfirmed: (FpSignal & { sym: string })[] = [];
  const seenSig = new Set<string>();
  const addSig = (sig: FpSignal, symbol: string) => {
    if (sig.t === "krj") return; // KISS setups removed — BOS / LQR / OFB only
    const isNonLiq = sig.t === "ofb";
    if ((sig.t !== "lqb" && sig.t !== "lqr" && !isNonLiq) || !sig.isClosed) return;
    if (sig.grade !== "A+" && sig.grade !== "A") return;
    if (!isNonLiq && Number(sig.liqUsd || 0) < minLiqUsd) return;
    const tfKey = sig.signalTf || (sig.setupMode === "OFB_DON48_1H" || sig.setupMode === "TREND_LIQ_1H" ? "1h" : "15m");
    const key = `${sig.t}:${symbol}:${tfKey}:${sig.causalConfirmTs ?? sig.ts}:${sig.side}`;
    if (seenSig.has(key)) return;
    seenSig.add(key);
    allConfirmed.push({ ...sig, sym: symbol });
  };
  for (const sig of sigData?.signals || []) addSig(sig, sym);
  for (const sig of bosRadar?.confirmed || []) addSig(sig, sig.sym || sym);
  allConfirmed.sort((a, b) => (b.causalConfirmTs || b.ts) - (a.causalConfirmTs || a.ts));

  // ---- Running dry PnL plumbing (1s dry-tick heartbeat) ----
  const dryTrades = dryPnlTick?.trades || [];
  const liveMarks: Record<string, number> = {};
  if (dryPnlTick?.marks) {
    for (const k of Object.keys(dryPnlTick.marks)) {
      const v = Number(dryPnlTick.marks[k]);
      if (Number.isFinite(v) && v > 0) liveMarks[normCardSym(k)] = v;
    }
  }
  const cardPnl = (cardSym: string, side: string, entry: number, sl: number): CardPnl => {
    const tr = pickDryTradeFor(dryTrades, cardSym, side, entry);
    if (tr) {
      return {
        usd: Number(tr.unrealized_pnl_usd || 0),
        r: Number(tr.r_now || 0),
        mark: Number(tr.mark_price || 0),
        src: "trade",
        status: String(tr.status || ""),
      };
    }
    const mark = liveMarks[normCardSym(cardSym)] || 0;
    const e = Number(entry || 0);
    const slp = Number(sl || 0);
    if (mark > 0 && e > 0 && slp > 0 && Math.abs(e - slp) > 0) {
      const dSign = side === "buy" || side === "long" ? 1 : -1;
      const r = ((mark - e) * dSign) / Math.abs(e - slp);
      return { usd: r * VIRT_RISK_USD, r, mark, src: "virtual" };
    }
    if (mark > 0) return { usd: null, r: null, mark, src: "mark" };
    return { usd: null, r: null, mark: null, src: null };
  };

  const matchScope = (sName: string) => !marketOnly || sName === sym;
  const matchSide = (side: "buy" | "sell" | "long" | "short") =>
    sideFilter === "all" || (sideFilter === "buy" ? (side === "buy" || side === "long") : (side === "sell" || side === "short"));
  const notMuted = (setupType: string | undefined, fallback?: string) =>
    !mutedStrategies[strategyFamilyKey(String(setupType || fallback || ""))];

  const latestSpikeTs = signals.reduce((mx, r) => Math.max(mx, Number(r.confirmedAt || 0)), 0);
  const spikeCutoffSec = spikeWindow === "24h" && latestSpikeTs > 0 ? latestSpikeTs - 86400 : 0;

  const scopedWatches = allWatches.filter((w) => matchScope(w.sym) && matchSide(w.side) && notMuted(w.setupMode, w.t));
  const scopedConfirmed = allConfirmed.filter((s) => matchScope(s.sym) && matchSide(s.side) && notMuted(s.setupMode, s.t));
  const scopedSpikeWatches = watches.filter((w) => matchScope(w.sym) && matchSide(w.side));
  const scopedSpikeRows = signals.filter(
    (s) => matchScope(s.sym) && matchSide(s.side) && (spikeCutoffSec === 0 || Number(s.confirmedAt || 0) >= spikeCutoffSec),
  );

  const replayBarIdx = useTerminalStore((st) => st.replayBarIdx);
  const hoverIdx = useTerminalStore((st) => st.hoverIdx);
  // Negative Z-score liquidation (suppressed) for long & short — synced with Header bar selection.
  const candles = data?.candles;
  const lastIdx =
    candles && candles.length
      ? (hoverIdx >= 0 && hoverIdx < candles.length
          ? hoverIdx
          : replayBarIdx >= 0 && replayBarIdx < candles.length
            ? replayBarIdx
            : candles.length - 1)
      : -1;
  const longNegZ = lastIdx >= 0 ? computeLiqZNeg(candles, lastIdx, "long") : null;
  const shortNegZ = lastIdx >= 0 ? computeLiqZNeg(candles, lastIdx, "short") : null;

  const bosCount = scopedWatches.length + scopedConfirmed.length;
  const spikeTotalCount = scopedSpikeWatches.length + scopedSpikeRows.length;
  const totalCount = bosCount + spikeTotalCount;

  const scopedSleeveSignals = (strategySleeves?.confirmedSignals || []).filter(
    (sg) => matchScope(sg.sym) && matchSide(sg.side) && notMuted(sg.shortCode),
  );
  const scopedSleeveWatches = (strategySleeves?.armedWatches || []).filter(
    (w) => matchScope(w.sym) && matchSide(w.side) && notMuted(w.shortCode),
  );
  const sleeveBaskets = strategySleeves?.crossSectionalBaskets || [];
  const sleeveMatrix = strategySleeves?.symbolCriteriaMatrix || [];
  const sleevesCount = scopedSleeveSignals.length + scopedSleeveWatches.length;

  const jumpToMarketTf = (targetSym: string, targetTf?: string) => {
    const st = useTerminalStore.getState();
    if (targetSym && st.sym !== targetSym) st.setSym(targetSym);
    if (targetTf && st.tf !== targetTf) st.setTf(targetTf);
  };

  const visibleSetupWatches =
    setupTab === "spikes" || setupTab === "sleeves"
      ? []
      : scopedWatches.filter((w) => (setupTab === "bos" ? w.t !== "ofb" : true));
  const visibleSetupConfirmed =
    setupTab === "spikes" || setupTab === "sleeves"
      ? []
      : scopedConfirmed.filter((s) => (setupTab === "bos" ? s.t !== "ofb" : true));
  const showSpikesSection = setupTab === "all" || setupTab === "spikes";

  const coverageTitle = coverage.total > 0
    ? `Ready: ${coverage.ready} · Queued: ${coverage.pending} · Delayed: ${coverage.delayed} · Unavailable: ${coverage.unavailable}`
    : "Initializing 97-market scanner";

  return (
    <section className="trade-signals-panel" aria-label="Trade signal monitor">
      {/* Sticky Compact Controls Header */}
      <div className="sig-sticky-head">
        <div className="trade-monitor-banner">
          <div className="sig-status-group" title={coverageTitle}>
            <span className={`sig-pulse-dot ${coverage.ready > 0 ? "is-live" : "is-wait"}`} aria-hidden="true" />
            <span className="sig-status-text">
              {coverage.total > 0 ? `${coverage.ready}/${coverage.total} Live` : "Scanning…"}
            </span>
            {coverage.unavailable > 0 && (
              <span className="sig-unavail-chip">{coverage.unavailable} off</span>
            )}
          </div>

          <div className="trade-sound-controls">
            <button
              type="button"
              className="sig-mini-pill"
              onClick={() => useTerminalStore.getState().setDrawer(true, "strats")}
              title="Strategy Lab — per-strategy performance, ranges, enable/disable"
            >
              <Activity size={12} aria-hidden="true" /> Lab
            </button>
            <button
              type="button"
              className={`sig-mini-pill ${marketOnly ? "is-on" : ""}`}
              onClick={() => setMarketOnly((v) => !v)}
              title={marketOnly ? `Showing ${sym} only — click for all markets` : `Filter to ${sym} only`}
            >
              {marketOnly ? sym : "All"}
            </button>
            <button
              type="button"
              className={`sig-mini-pill ${sideFilter === "sell" ? "is-short" : sideFilter === "buy" ? "is-long" : ""}`}
              onClick={() => setSideFilter((cur) => (cur === "all" ? "sell" : cur === "sell" ? "buy" : "all"))}
              title="Cycle direction filter: All → Short → Long"
            >
              {sideFilter === "all" ? "L+S" : sideFilter === "sell" ? "Short" : "Long"}
            </button>
            <button
              type="button"
              className={`sig-mini-pill ${spikeWindow === "24h" ? "is-on" : ""}`}
              onClick={() => setSpikeWindow((w) => (w === "24h" ? "7d" : "24h"))}
              title="Toggle Spike log lookback window (24h fresh vs 7d full history)"
            >
              {spikeWindow}
            </button>
            <button
              type="button"
              className={`sig-mini-pill ${sound ? "is-on" : ""}`}
              role="switch"
              aria-label="Trade signal sound"
              aria-checked={sound}
              onClick={() => { if (!sound) ensureAudioCtx(); setSound(!sound); }}
              title="Toggle alert chime"
            >
              <SoundIcon size={12} aria-hidden="true" />
            </button>
            <button
              type="button"
              className="sig-mini-pill"
              onClick={() => playBosSignalChime("confirm", "buy", true, true)}
              title="Test alert chime"
              aria-label="Test sound"
            >
              <Volume2 size={12} aria-hidden="true" />
            </button>
            <button
              type="button"
              className={`sig-mini-pill ${showRules ? "is-on" : ""}`}
              onClick={() => setShowRules((v) => !v)}
              title="Toggle strategy rules summary"
              aria-label="Strategy rules"
            >
              <HelpCircle size={12} aria-hidden="true" />
            </button>
          </div>
        </div>

        <div className="trade-setup-tabs" role="tablist" aria-label="Filter signal feed">
          <button
            type="button"
            role="tab"
            aria-selected={setupTab === "all"}
            className={`trade-setup-tab ${setupTab === "all" ? "is-active" : ""}`}
            onClick={() => setSetupTab("all")}
          >
            All <span className="trade-tab-count">{totalCount}</span>
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={setupTab === "bos"}
            className={`trade-setup-tab is-bos ${setupTab === "bos" ? "is-active" : ""}`}
            onClick={() => setSetupTab("bos")}
          >
            BOS <span className="trade-tab-count">{bosCount}</span>
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={setupTab === "spikes"}
            className={`trade-setup-tab is-spikes ${setupTab === "spikes" ? "is-active" : ""}`}
            onClick={() => setSetupTab("spikes")}
          >
            Spikes <span className="trade-tab-count">{spikeTotalCount}</span>
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={setupTab === "sleeves"}
            className={`trade-setup-tab ${setupTab === "sleeves" ? "is-active" : ""}`}
            onClick={() => setSetupTab("sleeves")}
            title="12 Walk-Forward Validated 4H/1D Institutional Sleeves"
          >
            Sleeves <span className="trade-tab-count">{sleevesCount}</span>
          </button>
        </div>

        {replay && <p className="trade-monitor-note">Replay open — live alerts muted.</p>}

        {showRules && (
          <div className="trade-rule">
            <p>
              <b>1H EMA 89 &amp; 1H EMA 233 Master Law:</b> Every trade sleeve requires strict 1H EMA 89 &amp; 1H EMA 233 stack alignment (+ macro 4H EMA 233 non-contradiction).
            </p>
            <p>
              <b>BOS / LQR / OFB:</b> 15m &amp; 1H Liquidation Squeeze/Reclaim + 1H 48-Bar Donchian Orderflow Breakout (≥1.35x vol, |CLV| ≥ 0.45, 5.5x 1H ATR Chandelier).
            </p>
            <p>
              <b>12 Institutional Sleeves (4H/1D):</b> Closed-candle only (`S04`, `S17`, `S19`, `S20`–`S28`) · Cold OOS PF 1.39 · 6Y Sharpe 2.44.
            </p>
          </div>
        )}
      </div>

      {/* Opposite-Side Liquidation Suppression Z-Score gate card (long & short) */}
      {setupTab !== "sleeves" && (longNegZ || shortNegZ) && (
        <div className="negate-z-card" aria-label="Negative liquidation Z-score gate">
          <div className="negate-z-head">
            <span><Gauge size={12} aria-hidden="true" /> Opposite-Side Liq Z Gate</span>
            <small>15m BOS · 1H EMA89/233 trend</small>
          </div>
          <div className="negate-z-grid">
            <div className={`negate-z-cell ${longNegZ?.suppressed ? "is-ready" : ""}`}>
              <span className="negate-z-label tone-down">Long-Liq</span>
              <span className="negate-z-val">
                {longNegZ == null ? "—" : `${longNegZ.z >= 0 ? "+" : ""}${longNegZ.z.toFixed(2)}σ`}
              </span>
              <span className="negate-z-state">
                {longNegZ == null
                  ? "—"
                  : longNegZ.suppressed
                    ? "SUPPRESSED · gate open"
                    : longNegZ.z >= 2.0
                      ? "SPIKING (+Z ≥ 2σ)"
                      : "active · need ≤ -1σ"}
              </span>
            </div>
            <div className={`negate-z-cell ${shortNegZ?.suppressed ? "is-ready" : ""}`}>
              <span className="negate-z-label tone-up">Short-Liq</span>
              <span className="negate-z-val">
                {shortNegZ == null ? "—" : `${shortNegZ.z >= 0 ? "+" : ""}${shortNegZ.z.toFixed(2)}σ`}
              </span>
              <span className="negate-z-state">
                {shortNegZ == null
                  ? "—"
                  : shortNegZ.suppressed
                    ? "SUPPRESSED · gate open"
                    : shortNegZ.z >= 2.0
                      ? "SPIKING (+Z ≥ 2σ)"
                      : "active · need ≤ -1σ"}
              </span>
            </div>
          </div>
          <p className="negate-z-note">
            15m BOS along the HTF trend requires the non-spiking side liquidation to be suppressed
            (neg Z ≤ −1σ): short-squeeze longs suppress long-liqs; dip/cascade entries suppress short-liqs.
          </p>
        </div>
      )}

      {/* SINGLE UNIFIED SCROLLABLE VIEWPORT */}
      <div className="trade-scroll-viewport" role="region" aria-label="Scrollable signals and watches">
        {setupTab === "sleeves" && (
          <div className="flex flex-col gap-1.5 px-1.5 py-1">
            <div className="flex items-center justify-between gap-1.5 px-2 py-1 rounded bg-[#0c1424] border border-[#1d2b44] text-[10px] text-[#9db0d1]">
              <span className="font-semibold text-[#dbe7ff]">12 Sleeves · OOS PF 1.39 · Sharpe 2.44</span>
              <div className="inline-flex items-center gap-1">
                {([
                  ["signals", `Signals (${scopedSleeveSignals.length})`],
                  ["baskets", `Baskets (${sleeveBaskets.length})`],
                  ["gates", `${sym} (${sleeveMatrix.length})`],
                ] as const).map(([id, lbl]) => (
                  <button
                    key={id}
                    type="button"
                    onClick={() => setSleeveView(id)}
                    className={`sig-mini-pill ${sleeveView === id ? "is-on" : ""}`}
                  >
                    {lbl}
                  </button>
                ))}
              </div>
            </div>

            {sleeveView === "signals" && (
              <>
                {scopedSleeveWatches.slice(0, 6).map((w) => (
                  <button
                    key={`slw:${w.strategyId}:${w.sym}:${w.barTs}`}
                    type="button"
                    className="trade-bos-card is-watch is-bos"
                    onClick={() => jumpToMarketTf(w.sym, w.tf)}
                  >
                    <div className="sig-row-top">
                      <div className="sig-sym-cluster">
                        <span className="sig-sym">{w.sym}</span>
                        <span className={`sig-dir-tag ${w.side === "buy" ? "is-up" : "is-down"}`}>
                          {w.side === "buy" ? "ARMED LONG" : "ARMED SHORT"}
                        </span>
                        <span className="sig-mode-tag">{w.shortCode} · {w.tf.toUpperCase()}</span>
                      </div>
                      <span className="sig-grade-badge">{w.passedGates}/{w.totalGates}</span>
                    </div>
                    <div className="sig-swap-foot">
                      <div className="sig-foot-rest">
                        <span>{w.strategyName} · Need: {w.missingGate}</span>
                        <SigPnlChip pnl={cardPnl(w.sym, w.side, 0, 0)} />
                      </div>
                    </div>
                  </button>
                ))}

                {scopedSleeveSignals.map((sg) => (
                  <button
                    key={sg.id}
                    type="button"
                    className="trade-bos-card is-bos"
                    onClick={() => jumpToMarketTf(sg.sym, sg.tf)}
                  >
                    <div className="sig-row-top">
                      <div className="sig-sym-cluster">
                        <span className="sig-sym">{sg.sym}</span>
                        <span className={`sig-dir-tag ${sg.side === "buy" ? "is-up" : "is-down"}`}>
                          {sg.side === "buy" ? "LONG" : "SHORT"}
                        </span>
                        <span className="sig-mode-tag">{sg.shortCode} · {sg.tf.toUpperCase()}</span>
                      </div>
                      <div className="sig-meta-right">
                        <span className={`sig-grade-badge ${sg.grade === "A+" ? "is-aplus" : ""}`}>
                          PF {sg.oosPf.toFixed(2)}
                        </span>
                        <span className="sig-time-txt">{sg.barsAgo === 0 ? "Latest close" : `${sg.barsAgo}b ago`}</span>
                      </div>
                    </div>

                    <div className="sig-plan-strip">
                      <div className="sig-kv">
                        <span className="sig-k">Entry</span>
                        <span className="sig-v">{fmtPx(sg.entryPrice)}</span>
                      </div>
                      <div className="sig-kv">
                        <span className="sig-k">SL</span>
                        <span className="sig-v tone-down">{fmtPx(sg.sl)}</span>
                      </div>
                      <div className="sig-kv">
                        <span className="sig-k">TP1</span>
                        <span className="sig-v tone-up">{fmtPx(sg.tp1)}</span>
                      </div>
                      <div className="sig-kv sig-kv-right">
                        <span className="sig-k">2R</span>
                        <span className="sig-v tone-up">{fmtPx(sg.tp2r)}</span>
                      </div>
                    </div>

                    <SigPnlChip pnl={cardPnl(sg.sym, sg.side, Number(sg.entryPrice || 0), Number(sg.sl || 0))} />

                    <div className="sig-swap-foot">
                      <div className="sig-foot-rest">
                        <span>{sg.strategyName} · {sg.exitRule}</span>
                        <span
                          role="button"
                          tabIndex={0}
                          onClick={(e) => void stagePaperFromCard(e, `slv:${sg.id}`, {
                            sym: sg.sym,
                            tf: sg.tf.toUpperCase(),
                            side: sg.side,
                            entry: Number(sg.entryPrice),
                            sl: Number(sg.sl),
                            tp: Number(sg.tp2r || sg.tp1),
                            setup_type: `${sg.shortCode}_${sg.strategyName.toUpperCase().replace(/[^A-Z0-9]+/g, "_").slice(0, 22)}`,
                            order_type: "MARKET",
                          })}
                          className={`ml-auto px-1.5 py-0.5 rounded text-[9px] font-bold border ${
                            stagedKeys[`slv:${sg.id}`] === "ok"
                              ? "bg-emerald-500/20 text-emerald-200 border-emerald-400/40"
                              : stagedKeys[`slv:${sg.id}`] === "err"
                              ? "bg-rose-500/20 text-rose-200 border-rose-400/40"
                              : "bg-sky-500/15 hover:bg-sky-500/30 text-sky-200 border-sky-400/35"
                          }`}
                          title="Stage into Dry-Run Paper Blotter"
                        >
                          {stagedKeys[`slv:${sg.id}`] === "ok" ? "Paper ✓" : stagedKeys[`slv:${sg.id}`] === "busy" ? "…" : "+ Paper"}
                        </span>
                      </div>
                      <div className="sig-foot-hover">
                        <span>{sg.confirmUtc}</span>
                        <span className="sig-hover-cta">View {sg.sym} {sg.tf.toUpperCase()} →</span>
                      </div>
                    </div>
                  </button>
                ))}

                {scopedSleeveSignals.length === 0 && scopedSleeveWatches.length === 0 && (
                  <div className="trade-log-empty">
                    <Layers size={18} aria-hidden="true" />
                    <strong>{strategySleeves ? "No closed-bar sleeve signals match filter" : "Loading 12-sleeve scanner…"}</strong>
                    <span>Switch to All markets or check S19/S28 Baskets &amp; {sym} Gates above.</span>
                  </div>
                )}
              </>
            )}

            {sleeveView === "baskets" && (
              <div className="flex flex-col gap-2">
                {sleeveBaskets.map((b) => (
                  <div key={b.strategyId} className="rounded bg-[#0b1322] border border-[#1d2b44] p-2 text-[10.5px]">
                    <div className="flex items-center justify-between mb-1.5">
                      <span className="font-bold text-[#eef4ff]">{b.shortCode} · {b.name}</span>
                      <span className="font-mono text-[#9db0d1]">{b.cadence} · PF {b.oosPf.toFixed(2)}</span>
                    </div>
                    <div className="grid grid-cols-2 gap-1.5">
                      <div className="flex flex-col gap-0.5">
                        <span className="text-[9.5px] font-semibold text-[#00e5a8]">LONG (+50%)</span>
                        {b.longLegs.map((lg) => (
                          <button
                            key={lg.sym}
                            type="button"
                            onClick={() => jumpToMarketTf(lg.sym, b.tf)}
                            className="flex items-center justify-between px-1.5 py-0.5 rounded bg-[#00e5a8]/10 hover:bg-[#00e5a8]/20 text-left font-mono"
                            title={lg.driver}
                          >
                            <span className="font-semibold text-[#eef4ff]">{lg.sym}</span>
                            <span className="text-[#00e5a8]">+{lg.weightPct.toFixed(1)}%</span>
                          </button>
                        ))}
                      </div>
                      <div className="flex flex-col gap-0.5">
                        <span className="text-[9.5px] font-semibold text-[#ff3b6b]">SHORT (-50%)</span>
                        {b.shortLegs.map((lg) => (
                          <button
                            key={lg.sym}
                            type="button"
                            onClick={() => jumpToMarketTf(lg.sym, b.tf)}
                            className="flex items-center justify-between px-1.5 py-0.5 rounded bg-[#ff3b6b]/10 hover:bg-[#ff3b6b]/20 text-left font-mono"
                            title={lg.driver}
                          >
                            <span className="font-semibold text-[#eef4ff]">{lg.sym}</span>
                            <span className="text-[#ff3b6b]">{lg.weightPct.toFixed(1)}%</span>
                          </button>
                        ))}
                      </div>
                    </div>
                  </div>
                ))}
              </div>
            )}

            {sleeveView === "gates" && (
              <div className="flex flex-col gap-1">
                {sleeveMatrix.map((row) => {
                  const active = row.status === "SIGNAL_ACTIVE" || row.status === "BASKET_LONG" || row.status === "BASKET_SHORT";
                  const armed = row.status === "ARMED";
                  return (
                    <div
                      key={row.strategyId}
                      className="flex items-center justify-between gap-2 px-2 py-1.5 rounded bg-[#0b1322] border border-[#1d2b44] text-[10.5px]"
                      title={row.criteriaChecks.map((ck) => `${ck.passed ? "✓" : "✗"} ${ck.label}: ${ck.actual}`).join(" | ")}
                    >
                      <div className="min-w-0 truncate">
                        <span className="font-mono font-bold text-[#eef4ff] mr-1.5">{row.shortCode}</span>
                        <span className="text-[#9db0d1]">{row.strategyName}</span>
                      </div>
                      <div className="inline-flex items-center gap-1.5 shrink-0 font-mono text-[9.5px]">
                        <span className="text-[#7f93b8]">{row.tf.toUpperCase()}</span>
                        <span className={active ? "text-[#00e5a8] font-bold" : armed ? "text-amber-300 font-semibold" : "text-[#7f93b8]"}>
                          {row.passedGates}/{row.totalGates} · {row.status.replace("_", " ")}
                        </span>
                      </div>
                    </div>
                  );
                })}
                {sleeveMatrix.length === 0 && (
                  <div className="trade-log-empty">
                    <Layers size={18} aria-hidden="true" />
                    <strong>No 4H/1D perpetual history for {sym}</strong>
                    <span>Select a core Binance perpetual (BTC, ETH, SOL, DOGE, XRP…) to inspect live sleeve gates.</span>
                  </div>
                )}
              </div>
            )}
          </div>
        )}

        {visibleSetupWatches.length > 0 && (
          <>
            <div className="trade-sec-divider is-watch">
              <span>Forming Watches ({visibleSetupWatches.length})</span>
              <small>Live intrabar</small>
            </div>
            {visibleSetupWatches.map((watch) => {
              const isOfb = watch.t === "ofb";
              return (
                <button
                  type="button"
                  className={`trade-bos-card is-watch ${isOfb ? "is-ofb" : "is-bos"}`}
                  key={`bosw:${watch.t || "lqb"}:${watch.sym}:${watch.tf || "15m"}:${watch.spikeTs}:${watch.side}`}
                  onClick={() => onInspectBosWatch(watch)}
                >
                  <div className="sig-card-top">
                    <span className={`trade-side ${watch.side === "buy" ? "tone-up" : "tone-down"}`}>
                      {watch.side === "buy" ? "LONG" : "SHORT"}
                    </span>
                    <strong className="sig-sym">{watch.sym}</strong>
                    <span className={`trade-tier trade-tier-${watch.grade === "A+" ? "A" : "B"}`}>{watch.grade}</span>
                    <span className="trade-bos-mode">{bosModeLabel(watch.setupMode)}</span>
                    <span className={`sig-state-pill ${watch.formingBreaksWatch ? "is-hot" : ""}`}>
                      <Clock3 size={10} aria-hidden="true" />
                      {isOfb
                        ? (watch.formingBreaksWatch ? `Brk · ${watch.barsRemaining}m` : `Don48 · ${watch.barsRemaining}m`)
                        : (watch.formingBreaksWatch ? `Closing · ${watch.barsRemaining}b` : `Wait Close · ${watch.barsRemaining}b`)}
                    </span>
                    <ChevronRight className="sig-chevron" size={13} aria-hidden="true" />
                  </div>

                  <div className="sig-kv-grid">
                    <div className="sig-kv">
                      <span className="sig-k">{isOfb ? "Trigger" : `${(watch.tf || "15m").toUpperCase()} Close BOS`}</span>
                      <span className="sig-v">{watch.side === "buy" ? ">" : "<"} {fmtPx(watch.watchLevel)}</span>
                    </div>
                    <div className="sig-kv">
                      <span className="sig-k">{isOfb ? "Stack · Vol" : watch.t === "lqr" ? `${watch.side === "buy" ? "L-Liq" : "S-Liq"} · Z` : "Liq Est · Z"}</span>
                      <span className="sig-v">
                        {isOfb
                          ? `${(watch.linesHit || []).slice(0, 2).join("+") || "1H_E89/233"} · ${watch.volRatio ?? "--"}x`
                          : `${fmtUsd(watch.liqUsd)} · Z${Number(watch.liqZ || 0).toFixed(1)}`}
                      </span>
                    </div>
                    <div className="sig-kv sig-kv-right">
                      <span className="sig-k">{isOfb ? "Vol · Prob" : "Win · EV"}</span>
                      <span className="sig-v tone-up">
                        {isOfb
                          ? `${watch.volRatio ?? "--"}x · P${(Number(watch.probability || 0) * 100).toFixed(0)}%`
                          : `P${(Number(watch.probability || 0) * 100).toFixed(0)}% · +${Number(watch.expectedR || 0).toFixed(1)}R`}
                      </span>
                    </div>
                  </div>

                  <div className="sig-swap-foot">
                    <div className="sig-foot-rest">
                      <span>{isOfb ? `Est SL ${fmtPx(watch.estSl)} · Tgt ${fmtPx(watch.estTp2r)}` : `Est SL ${fmtPx(watch.estSl)} · VWAP ${Number(watch.vwapZ || 0).toFixed(1)}σ`}</span>
                      <span className="sig-ev-chip">EV +{Number(watch.expectedR || 0).toFixed(2)}R</span>
                      <SigPnlChip pnl={cardPnl(watch.sym, watch.side, Number(watch.watchLevel || 0), Number(watch.estSl || 0))} />
                      {!isOfb && watch.t !== "lqr" && watch.setupMode !== "TREND_LIQ_1H" && (() => {
                        const gateZ = watch.setupMode === "TREND_SQZ_15M"
                          ? (watch.side === "buy" ? Number(watch.longLiqZNeg || 0) : Number(watch.shortLiqZNeg || 0))
                          : (watch.side === "buy" ? Number(watch.shortLiqZNeg || 0) : Number(watch.longLiqZNeg || 0));
                        const open = gateZ <= -1.0;
                        return <span className={`sig-gate-chip ${open ? "is-open" : "is-closed"}`}>Gate {open ? "OPEN" : "closed"} {gateZ.toFixed(1)}σ</span>;
                      })()}
                    </div>
                    <div className="sig-foot-hover">
                      <span>{isOfb ? (watch.trailRule || "Chandelier Trail") : `${watch.t === "lqr" ? (watch.side === "buy" ? "L-Liq" : "S-Liq") : "Liq"} ${fmtUsd(watch.liqUsd)} · Z${Number(watch.liqZ || 0).toFixed(1)}`}</span>
                      <span className="sig-hover-cta">Focus {watch.tf || "15m"} chart →</span>
                    </div>
                  </div>
                </button>
              );
            })}
          </>
        )}

        {visibleSetupConfirmed.length > 0 && (
          <>
            <div className="trade-sec-divider is-confirm">
              <span>Confirmed Setups ({visibleSetupConfirmed.length})</span>
              <small>Click to focus &amp; fill Risk</small>
            </div>
            {visibleSetupConfirmed.map((sig) => {
              const isOfb = sig.t === "ofb";
              const slDist = stopPctText(sig.retestEntry, sig.sl);
              return (
                <button
                  type="button"
                  className={`trade-bos-card is-confirm ${isOfb ? "is-ofb" : "is-bos"}`}
                  key={`bosc:${sig.t}:${sig.sym}:${sig.signalTf || "15m"}:${sig.causalConfirmTs ?? sig.ts}:${sig.side}`}
                  onClick={() => onInspectBosSignal(sig)}
                >
                  <div className="sig-card-top">
                    <span className={`trade-side ${sig.side === "buy" ? "tone-up" : "tone-down"}`}>
                      {sig.side === "buy" ? "LONG" : "SHORT"}
                    </span>
                    <strong className="sig-sym">{sig.sym}</strong>
                    <span className={`trade-tier trade-tier-${sig.grade === "A+" ? "A" : "B"}`}>{sig.grade || "B"}</span>
                    <span className="trade-bos-mode">{bosModeLabel(sig.setupMode)}</span>
                    <time className="sig-time" dateTime={new Date((sig.causalConfirmTs || sig.ts) * 1000).toISOString()}>
                      {formatUtc(sig.causalConfirmTs || sig.ts)}
                    </time>
                    <ChevronRight className="sig-chevron" size={13} aria-hidden="true" />
                  </div>

                  <div className="sig-kv-grid">
                    <div className="sig-kv">
                      <span className="sig-k">Entry</span>
                      <span className="sig-v">{fmtPx(sig.retestEntry)}</span>
                    </div>
                    <div className="sig-kv">
                      <span className="sig-k">Stop {slDist ? `(${slDist})` : ""}</span>
                      <span className="sig-v tone-down">{fmtPx(sig.sl)}</span>
                    </div>
                    <div className="sig-kv sig-kv-right">
                      <span className="sig-k">{isOfb ? "2.5R Ref" : "2R Target"}</span>
                      <span className="sig-v tone-up">{fmtPx(sig.tp2r)}</span>
                    </div>
                  </div>

                  <div className="sig-swap-foot">
                    <div className="sig-foot-rest">
                      <span>
                        {isOfb
                          ? `${(sig.linesHit || []).join("+") || "1H_E89/233"} · Vol ${sig.volRatio ?? "--"}x`
                          : `${sig.t === "lqr" ? (sig.side === "buy" ? "L-Liq" : "S-Liq") : "Liq"} ${fmtUsd(Number(sig.liqUsd || 0))} · Z${Number(sig.liqZ || 0).toFixed(1)}`}
                      </span>
                      <span className="sig-ev-chip">
                        P{(Number(sig.probability || 0) * 100).toFixed(0)}% · EV +{Number(sig.expectedR || 0).toFixed(2)}R
                      </span>
                      <SigPnlChip pnl={cardPnl(sig.sym, sig.side, Number(sig.retestEntry || 0), Number(sig.sl || 0))} />
                      {Number(sig.retestEntry) > 0 && Number(sig.sl) > 0 && Number(sig.tp2r) > 0 && (() => {
                        const pk = `bos:${sig.t}:${sig.sym}:${sig.causalConfirmTs ?? sig.ts}:${sig.side}`;
                        return (
                          <span
                            role="button"
                            tabIndex={0}
                            onClick={(e) => void stagePaperFromCard(e, pk, {
                              sym: sig.sym,
                              tf: String(sig.signalTf || "15m").toUpperCase(),
                              side: sig.side,
                              entry: Number(sig.retestEntry),
                              sl: Number(sig.sl),
                              tp: Number(sig.tp2r),
                              setup_type: String(sig.setupMode || sig.t || "BOS").toUpperCase(),
                              order_type: "LIMIT",
                            })}
                            className={`px-1.5 py-0.5 rounded text-[9px] font-bold border ${
                              stagedKeys[pk] === "ok"
                                ? "bg-emerald-500/20 text-emerald-200 border-emerald-400/40"
                                : stagedKeys[pk] === "err"
                                ? "bg-rose-500/20 text-rose-200 border-rose-400/40"
                                : "bg-sky-500/15 hover:bg-sky-500/30 text-sky-200 border-sky-400/35"
                            }`}
                            title="Stage into Dry-Run Paper Blotter"
                          >
                            {stagedKeys[pk] === "ok" ? "Paper ✓" : stagedKeys[pk] === "busy" ? "…" : "+ Paper"}
                          </span>
                        );
                      })()}
                      {!isOfb && sig.t !== "lqr" && sig.setupMode !== "TREND_LIQ_1H" && (() => {
                        const gateZ = sig.setupMode === "TREND_SQZ_15M"
                          ? (sig.side === "buy" ? Number(sig.longLiqZNeg || 0) : Number(sig.shortLiqZNeg || 0))
                          : (sig.side === "buy" ? Number(sig.shortLiqZNeg || 0) : Number(sig.longLiqZNeg || 0));
                        const open = gateZ <= -1.0;
                        return <span className={`sig-gate-chip ${open ? "is-open" : "is-closed"}`}>Gate {open ? "OPEN" : "closed"} {gateZ.toFixed(1)}σ</span>;
                      })()}
                    </div>
                    <div className="sig-foot-hover">
                      <span>
                        {isOfb
                          ? `BE@+1R ${sig.beLevel ? fmtPx(sig.beLevel) : "--"} · ${sig.trailRule || "ATR Chand"}`
                          : `VWAP ${Number(sig.vwapZ || 0).toFixed(2)}σ · P${(Number(sig.probability || 0) * 100).toFixed(0)}%`}
                      </span>
                      <span className="sig-hover-cta">Open &amp; Size →</span>
                    </div>
                  </div>
                </button>
              );
            })}
          </>
        )}

        {showSpikesSection && scopedSpikeWatches.length > 0 && (
          <>
            {(["neg", "pos"] as const).map((pol) => {
              const polWatches = scopedSpikeWatches.filter((w) => spikePolarity(w.side) === pol);
              if (!polWatches.length) return null;
              return (
                <div key={`spw-${pol}`}>
                  <div className={`trade-sec-divider is-watch is-${pol}`}>
                    <span>{pol === "neg" ? "Negative · Long-Liq" : "Positive · Short-Liq"} Watches ({polWatches.length})</span>
                    <small>Pending close break</small>
                  </div>
                  {polWatches.map((watch) => (
              <button
                type="button"
                className="trade-watch sig-center"
                key={`${watch.sym}:${watch.side}:${watch.spikeAt}`}
                onClick={() => onInspectWatch?.(watch)}
              >
                <div className="sig-card-top">
                  <span className={`trade-side ${watch.side === "long" ? "tone-up" : "tone-down"}`}>
                    {watch.side === "long" ? "LONG" : "SHORT"}
                  </span>
                  <span className={`sig-polarity is-${spikePolarity(watch.side)}`}>{POLARITY_LABEL[spikePolarity(watch.side)]}</span>
                  <strong className="sig-sym">{watch.sym}</strong>
                  <span className="sig-state-pill"><Clock3 size={10} aria-hidden="true" /> Spike</span>
                  <time className="sig-time">{formatUtc(watch.spikeAt + SPIKE_BAR_SECONDS)}</time>
                  <ChevronRight className="sig-chevron" size={13} aria-hidden="true" />
                </div>
                <div className="sig-kv-grid">
                  <div className="sig-kv">
                    <span className="sig-k">Close Gate</span>
                    <span className="sig-v">{watch.side === "long" ? ">" : "<"} {fmtPx(watch.side === "long" ? watch.spikeHigh : watch.spikeLow)}</span>
                  </div>
                  <div className="sig-kv">
                    <span className="sig-k">{watch.side === "long" ? "L-Liq" : "S-Liq"}{Number.isFinite(watch.zScore) ? ` · Z${watch.zScore!.toFixed(1)}` : ""}</span>
                    <span className="sig-v">{fmtUsd(watch.liquidationUsd)}</span>
                  </div>
                  <div className="sig-kv sig-kv-right">
                    <span className="sig-k">Venue</span>
                    <span className="sig-v">{SPIKE_SOURCES[watch.source]}</span>
                  </div>
                </div>
                <div className="sig-swap-foot">
                  <div className="sig-foot-rest">
                    <span>Break gate {fmtPx(watch.side === "long" ? watch.spikeHigh : watch.spikeLow)} · stage on confirm</span>
                    <SigPnlChip pnl={cardPnl(watch.sym, watch.side, 0, 0)} />
                  </div>
                </div>
              </button>
              ))}
                </div>
              );
            })}
          </>
        )}

        {showSpikesSection && scopedSpikeRows.length > 0 && (
          <>
            {(["neg", "pos"] as const).map((pol) => {
              const polRows = scopedSpikeRows.filter((r) => spikePolarity(r.side) === pol);
              if (!polRows.length) return null;
              return (
                <div key={`splog-${pol}`}>
                  <div className={`trade-sec-divider is-${pol}`}>
                    <span>{pol === "neg" ? "Negative · Long-Liq Log" : "Positive · Short-Liq Log"} ({polRows.length})</span>
                    <small>Confirmed breakouts</small>
                  </div>
                  {polRows.map((signal) => (
              <button
                className="trade-log-card sig-center"
                onClick={() => onInspect(signal)}
                key={signal.id}
                type="button"
              >
                <div className="sig-card-top">
                  <span className={`trade-side ${signal.side === "long" ? "tone-up" : "tone-down"}`}>
                    {signal.side === "long" ? "LONG" : "SHORT"}
                  </span>
                  <span className={`sig-polarity is-${spikePolarity(signal.side)}`}>{POLARITY_LABEL[spikePolarity(signal.side)]}</span>
                  <strong className="sig-sym">{signal.sym}</strong>
                  {signal.tier && (
                    <span
                      className={`trade-tier trade-tier-${signal.tier}`}
                      title={`Conviction ${signal.tier} · ${signal.confluenceCount}/3 confirmations`}
                    >
                      {signal.tier}
                    </span>
                  )}
                  <time className="sig-time" dateTime={new Date(signal.confirmedAt * 1000).toISOString()}>
                    {formatUtc(signal.confirmedAt)}
                  </time>
                  <ChevronRight className="sig-chevron" size={13} aria-hidden="true" />
                </div>

                <div className="sig-kv-grid is-four">
                  <div className="sig-kv">
                    <span className="sig-k">{signal.side === "long" ? "L-Liq" : "S-Liq"}{Number.isFinite(signal.zScore) ? ` · Z${signal.zScore!.toFixed(1)}` : ""}</span>
                    <span className="sig-v">{fmtUsd(signal.liquidationUsd)}</span>
                  </div>
                  <div className="sig-kv">
                    <span className="sig-k">Thr</span>
                    <span className="sig-v">{fmtUsd(signal.thresholdUsd)}</span>
                  </div>
                  <div className="sig-kv">
                    <span className="sig-k">Break</span>
                    <span className="sig-v">{fmtPx(signal.side === "short" ? signal.spikeLow : signal.spikeHigh)}</span>
                  </div>
                  <div className="sig-kv sig-kv-right">
                    <span className="sig-k">Close</span>
                    <span className="sig-v">{fmtPx(signal.confirmClose)}</span>
                  </div>
                </div>

                <div className="sig-swap-foot">
                  <div className="sig-foot-rest">
                    <span>{SPIKE_SOURCES[signal.source]} · 1h EMA89/233 {signal.ema89 ? `${fmtPx(signal.ema89)} / ` : ""}{fmtPx(signal.ema233)}</span>
                    {signal.confluence && signal.confluence.length > 0 && (
                      <span className="trade-conf-chips">
                        {signal.confluence.map((k) => (
                          <span key={k} className="trade-conf-chip">{k.toUpperCase()}</span>
                        ))}
                      </span>
                    )}
                    <SigPnlChip pnl={cardPnl(signal.sym, signal.side, Number(signal.confirmClose || 0), Number(signal.side === "short" ? signal.spikeHigh : signal.spikeLow))} />
                  </div>
                  <div className="sig-foot-hover">
                    <span>{(signal.liquidationUsd / Math.max(1, signal.thresholdUsd)).toFixed(2)}x thr · Conf {signal.confluenceCount ?? 0}/3</span>
                      <span className="sig-hover-cta">Open 15m candle →</span>
                  </div>
                </div>
              </button>
              ))}
                </div>
              );
            })}
          </>
        )}

        {setupTab !== "sleeves" && visibleSetupWatches.length === 0 && visibleSetupConfirmed.length === 0 && (!showSpikesSection || (scopedSpikeWatches.length === 0 && scopedSpikeRows.length === 0)) && (
          <div className="trade-log-empty">
            <Activity size={20} aria-hidden="true" />
            <strong>{coverage.pending > 0 && coverage.ready === 0 ? "Scanning market catalog" : "No signals match filter"}</strong>
            <span>
              {fxOnlySelected
                ? `No exchange liquidation stream for spot FX (${sym}). Try All markets or check BOS setups.`
                : "Adjust All / BOS / Spikes / Sleeves or the direction filter above."}
            </span>
            {(marketOnly || sideFilter !== "all") && (
              <button
                type="button"
                className="shell-button"
                onClick={() => { setMarketOnly(false); setSideFilter("all"); }}
              >
                Reset filters
              </button>
            )}
          </div>
        )}
      </div>
    </section>
  );
});
