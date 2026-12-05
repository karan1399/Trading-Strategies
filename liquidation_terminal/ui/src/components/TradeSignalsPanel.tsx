import React, { useState } from "react";
import { Activity, Bell, BellOff, ChevronRight, Clock3, Radio, Target } from "lucide-react";
import { useShallow } from "zustand/react/shallow";
import { ensureAudioCtx, playBosSignalChime } from "../services/audioAlerts";
import { useTerminalStore } from "../store/terminalStore";
import { ActiveBosWatch, FpSignal, isFxSym } from "../types/terminal";
import { LiquidationSpike, SPIKE_BAR_SECONDS, SPIKE_SOURCES, TradeSpikeSignal } from "../utils/liquidationSpikeSignal";
import { fmtPx, fmtUsd } from "../utils/formatters";

const utcTime = new Intl.DateTimeFormat("en-GB", {
  timeZone: "UTC", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit",
});
function formatUtc(seconds: number) {
  return `${utcTime.format(seconds * 1000)} UTC`;
}

function bosModeLabel(setupMode?: string): string {
  if (setupMode === "COUNTER_1H") return "1H COUNTER";
  if (setupMode === "TREND_SQZ_15M") return "15M SQZ";
  if (setupMode === "TREND_PB_15M") return "15M PB";
  return "15M TREND";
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
  const { sym, signals, watches, coverage, sound, setSound, replay, sigData, bosRadar } = useTerminalStore(useShallow((s) => ({
    sym: s.sym, signals: s.tradeSpikeSignals, watches: s.tradeSpikeWatches,
    coverage: s.tradeSpikeCoverage, sound: s.tradeSpikeSound, setSound: s.setTradeSpikeSound, replay: s.replayBarIdx >= 0,
    sigData: s.sigData, bosRadar: s.bosRadar,
  })));
  const [scope, setScope] = useState<"all" | "market">("all");
  const [bosScope, setBosScope] = useState<"all" | "market">("all");
  const isAll = scope === "all";
  const rows = isAll ? signals : signals.filter((item) => item.sym === sym);
  const visibleWatches = isAll ? watches : watches.filter((item) => item.sym === sym);
  const SoundIcon = sound ? Bell : BellOff;
  const fxOnlySelected = !isAll && isFxSym(sym);
  const readyHeadline = coverage.total > 0
    ? `Scanning ${coverage.ready}/${coverage.total} markets`
    : "Initializing market scan";

  // ---- BOS A+ setups (from sigData current symbol + cross-market bosRadar) ----
  const minLiqUsd = 50000;
  const bosWatches: (ActiveBosWatch & { sym: string })[] = [];
  const seenWatch = new Set<string>();
  const addWatch = (w: ActiveBosWatch) => {
    if ((w.grade !== "A+" && w.grade !== "A")) return;
    if (Number(w.liqUsd || 0) < minLiqUsd) return;
    const symbol = w.sym || sym;
    const key = `${symbol}:${w.tf || "15m"}:${w.spikeTs}:${w.side}`;
    if (seenWatch.has(key)) return;
    seenWatch.add(key);
    bosWatches.push({ ...w, sym: symbol });
  };
  for (const w of sigData?.activeBosWatches || []) addWatch(w);
  for (const w of bosRadar?.watches || []) addWatch({ ...w, sym: w.sym || sym });
  bosWatches.sort((a, b) => (a.grade === "A+" ? -1 : 1) - (b.grade === "A+" ? -1 : 1) || b.barsRemaining - a.barsRemaining);

  const bosConfirmed: (FpSignal & { sym: string })[] = [];
  const seenSig = new Set<string>();
  const addSig = (sig: FpSignal, symbol: string) => {
    if (sig.t !== "lqb" || !sig.isClosed) return;
    if (sig.grade !== "A+" && sig.grade !== "A") return;
    if (Number(sig.liqUsd || 0) < minLiqUsd) return;
    const key = `${symbol}:${sig.signalTf || "15m"}:${sig.causalConfirmTs ?? sig.ts}:${sig.side}`;
    if (seenSig.has(key)) return;
    seenSig.add(key);
    bosConfirmed.push({ ...sig, sym: symbol });
  };
  for (const sig of sigData?.signals || []) addSig(sig, sym);
  for (const sig of bosRadar?.confirmed || []) addSig(sig, sig.sym || sym);
  bosConfirmed.sort((a, b) => (b.causalConfirmTs || b.ts) - (a.causalConfirmTs || a.ts));

  const bosIsAll = bosScope === "all";
  const visibleBosWatches = bosIsAll ? bosWatches : bosWatches.filter((w) => w.sym === sym);
  const visibleBosConfirmed = bosIsAll ? bosConfirmed : bosConfirmed.filter((s) => s.sym === sym);

  return (
    <section className="trade-signals-panel" aria-label="Trade signal monitor">
      <div className="trade-monitor-banner">
        <span className={`trade-monitor-status ${coverage.ready > 0 ? "tone-up" : "tone-warm"}`}>
          <Radio size={13} aria-hidden="true" /> {readyHeadline}
        </span>
        <div className="trade-sound-controls">
          <button type="button" className="shell-button" role="switch" aria-label="Trade signal sound" aria-checked={sound}
            onClick={() => { if (!sound) ensureAudioCtx(); setSound(!sound); }}>
            <SoundIcon size={13} aria-hidden="true" /> {sound ? "On" : "Off"}
          </button>
          <button type="button" className="shell-button" onClick={() => playBosSignalChime("confirm", "buy", true, true)}>Test sound</button>
        </div>
      </div>
      {coverage.total > 0 && (
        <div className="trade-coverage-strip" aria-label="Market scanner coverage">
          <span className="trade-coverage-pill is-ready">Ready {coverage.ready}</span>
          {coverage.pending > 0 && <span className="trade-coverage-pill is-pending">Queued {coverage.pending}</span>}
          {coverage.delayed > 0 && <span className="trade-coverage-pill is-delayed">Delayed {coverage.delayed}</span>}
          {coverage.unavailable > 0 && (
            <span className="trade-coverage-pill is-unavailable" title="Markets without 233 closed 4h bars or valid 15m liquidation history">
              Unavailable {coverage.unavailable}
            </span>
          )}
        </div>
      )}
      {replay && <p className="trade-monitor-note">Replay is open. Live alerts are muted.</p>}
      <details className="trade-rule">
        <summary>15m spike + confluence gate · close break · 4h EMA 233</summary>
        <p>Spike threshold is the highest of the 95th percentile, three times median liquidations, and 0.25% of median turnover. Each baseline uses the prior 96 bars for the same market and source.</p>
        <p>Before a spike arms a watch it must clear the order-flow confluence gate: at least two of three confirmations align with the setup — CLV closed-location value (|CLV| &gt; 0.3), VWZ48 value extension (|VWZ| &gt; 1.0), and a finished-auction zero-print at the relevant extreme. A spike with fewer than two confirmations is discarded. This gate is the validated edge: the raw spike trigger alone is net-negative after costs, while the confluence-gated entry is statistically significant OOS.</p>
        <p>A short-liquidation spike needs a close below its low within six bars, with the latest closed 4h candle below EMA 233. A long-liquidation spike uses the inverse rule. Signals are tiered by conviction: <b>A</b> = all three confirmations, <b>B</b> = two, <b>C</b> = baseline (feed without confirmation features).</p>
      </details>

      {/* ===== BOS A+ SETUP SECTION ===== */}
      {(visibleBosWatches.length > 0 || visibleBosConfirmed.length > 0) && (
        <div className="trade-bos-section" aria-label="BOS A+ setups">
          <div className="trade-bos-heading">
            <span><Target size={13} aria-hidden="true" /> BOS A+ Setups</span>
            <label>
              <span className="sr-only">BOS setup market filter</span>
              <select value={bosScope} onChange={(event) => setBosScope(event.target.value === "market" ? "market" : "all")}>
                <option value="all">All markets</option>
                <option value="market">{sym} only</option>
              </select>
            </label>
          </div>
          {visibleBosWatches.length > 0 && (
            <div className="trade-bos-subheading">
              <span>Pending BOS watches ({visibleBosWatches.length})</span>
              <small>{bosModeLabel()} · click to focus chart</small>
            </div>
          )}
          {visibleBosWatches.map((watch) => (
            <button
              type="button"
              className="trade-bos-card is-watch"
              key={`bosw:${watch.sym}:${watch.tf || "15m"}:${watch.spikeTs}:${watch.side}`}
              onClick={() => onInspectBosWatch(watch)}
              title={`Focus ${watch.sym} ${watch.tf || "15m"} chart on BOS ${watch.grade} ${watch.side} watch`}
            >
              <Clock3 size={14} aria-hidden="true" />
              <div className="trade-bos-main">
                <strong>
                  <span className={watch.side === "buy" ? "tone-up" : "tone-down"}>{watch.sym}</span>
                  {" · "}{watch.side === "buy" ? "Long" : "Short"}
                  <span className={`trade-tier trade-tier-${watch.grade === "A+" ? "a" : "b"}`}>{watch.grade}</span>
                  <span className="trade-bos-mode">{bosModeLabel(watch.setupMode)}</span>
                </strong>
                <span>
                  {watch.side === "buy" ? "Close >" : "Close <"} {fmtPx(watch.watchLevel)}
                  {watch.formingBreaksWatch ? " · BREAKING" : " · watching"} · {watch.barsRemaining} bars left
                </span>
              </div>
              <div className="trade-bos-value">
                <strong>{fmtUsd(watch.liqUsd)}</strong>
                <span>LiqZ {Number(watch.liqZ || 0).toFixed(1)}</span>
                <span className="trade-bos-prob">P{(Number(watch.probability || 0) * 100).toFixed(0)}% · {Number(watch.expectedR || 0).toFixed(1)}R</span>
              </div>
              <ChevronRight size={13} aria-hidden="true" />
            </button>
          ))}
          {visibleBosConfirmed.length > 0 && (
            <div className="trade-bos-subheading">
              <span>Confirmed BOS signals ({visibleBosConfirmed.length})</span>
              <small>click to focus chart</small>
            </div>
          )}
          {visibleBosConfirmed.map((sig) => (
            <button
              type="button"
              className="trade-bos-card is-confirm"
              key={`bosc:${sig.sym}:${sig.signalTf || "15m"}:${sig.causalConfirmTs ?? sig.ts}:${sig.side}`}
              onClick={() => onInspectBosSignal(sig)}
              title={`Focus ${sig.sym} ${sig.signalTf || "15m"} chart on confirmed BOS ${sig.grade || "B"} ${sig.side} signal`}
            >
              <Activity size={14} aria-hidden="true" />
              <div className="trade-bos-main">
                <strong>
                  <span className={sig.side === "buy" ? "tone-up" : "tone-down"}>{sig.sym}</span>
                  {" · "}{sig.side === "buy" ? "Long" : "Short"}
                  <span className={`trade-tier trade-tier-${sig.grade === "A+" ? "a" : "b"}`}>{sig.grade || "B"}</span>
                  <span className="trade-bos-mode">{bosModeLabel(sig.setupMode)}</span>
                </strong>
                <span>
                  Retest <b>{fmtPx(sig.retestEntry)}</b> · Stop <b className="tone-down">{fmtPx(sig.sl)}</b> · 2R <b className="tone-up">{fmtPx(sig.tp2r)}</b>
                </span>
              </div>
              <div className="trade-bos-value">
                <strong>{fmtUsd(sig.liqUsd)}</strong>
                <span>{formatUtc(sig.causalConfirmTs || sig.ts)}</span>
                <span className="trade-bos-prob">P{(Number(sig.probability || 0) * 100).toFixed(0)}% · {Number(sig.expectedR || 0).toFixed(1)}R</span>
              </div>
              <ChevronRight size={13} aria-hidden="true" />
            </button>
          ))}
        </div>
      )}

      {/* ===== 15m LIQUIDATION SPIKE FEED ===== */}
      {visibleWatches.length > 0 && (
        <div className="trade-watches" aria-label="Pending setups">
          <div className="trade-watches-heading">
            <span>Liquidation spike watches ({visibleWatches.length})</span>
            <small>Click to open 15m chart</small>
          </div>
          {visibleWatches.map((watch) => (
            <button
              type="button"
              className="trade-watch"
              key={`${watch.sym}:${watch.side}:${watch.spikeAt}`}
              onClick={() => onInspectWatch?.(watch)}
              title={`Open ${watch.sym} 15m chart at this pending spike`}
            >
              <Clock3 size={14} aria-hidden="true" />
              <div className="trade-watch-main">
                <strong>
                  <span className={watch.side === "long" ? "tone-up" : "tone-down"}>
                    {watch.sym}
                  </span>{" "}
                  · {watch.side === "long" ? "Long" : "Short"} watch
                </strong>
                <span>
                  {watch.side === "long" ? "Close >" : "Close <"} {fmtPx(watch.side === "long" ? watch.spikeHigh : watch.spikeLow)} · {formatUtc(watch.spikeAt + SPIKE_BAR_SECONDS)}
                </span>
              </div>
              <div className="trade-watch-value">
                <strong>{fmtUsd(watch.liquidationUsd)}</strong>
                <span>{SPIKE_SOURCES[watch.source]}</span>
              </div>
              <ChevronRight size={13} aria-hidden="true" />
            </button>
          ))}
        </div>
      )}
      <div className="trade-log-heading">
        <h3>Liquidation spike log ({rows.length})</h3>
        <label>
          <span className="sr-only">Signal log market filter</span>
          <select value={scope} onChange={(event) => setScope(event.target.value === "market" ? "market" : "all")}>
            <option value="all">All markets</option>
            <option value="market">{sym} only</option>
          </select>
        </label>
      </div>
      <div className="trade-log-list">
        {!rows.length && !visibleBosConfirmed.length && (
          <div className="trade-log-empty">
            <Activity size={20} aria-hidden="true" />
            <strong>{coverage.pending > 0 && coverage.ready === 0 ? "Scanning market catalog" : "No confirmed signals"}</strong>
            <span>
              {fxOnlySelected
                ? `The terminal has no exchange liquidation series for spot FX (${sym}).`
                : "Confirmed setups from all monitored markets appear here. Click any signal to jump to its 15m chart candle."}
            </span>
            {fxOnlySelected && (
              <button type="button" className="shell-button" onClick={() => setScope("all")}>
                Show all markets
              </button>
            )}
          </div>
        )}
        {rows.map((signal) => (
          <button className="trade-log-card" onClick={() => onInspect(signal)} key={signal.id} type="button"
            title={`Locate the ${signal.sym} confirmation candle on the 15m chart`}>
            <span className="trade-row-title">
              <span className={`trade-side ${signal.side === "long" ? "tone-up" : "tone-down"}`}>{signal.side === "long" ? "Long" : "Short"}</span>
              <strong>{signal.sym}</strong>
              {signal.tier && (
                <span className={`trade-tier trade-tier-${signal.tier}`} title={`Conviction ${signal.tier} · ${signal.confluenceCount}/3 confirmations`}>
                  {signal.tier}
                </span>
              )}
              <time dateTime={new Date(signal.confirmedAt * 1000).toISOString()}>{formatUtc(signal.confirmedAt)}</time>
              <ChevronRight size={14} aria-hidden="true" />
            </span>
            <span className="trade-row-metrics">
              <span>Spike <b>{fmtUsd(signal.liquidationUsd)}</b></span>
              <span>Threshold <b>{fmtUsd(signal.thresholdUsd)}</b></span>
              <span>Break <b>{fmtPx(signal.side === "short" ? signal.spikeLow : signal.spikeHigh)}</b></span>
              <span>Close <b>{fmtPx(signal.confirmClose)}</b></span>
            </span>
            <span className="trade-row-context">
              <span>{SPIKE_SOURCES[signal.source]}</span>
              <span>4h EMA 233 <b>{fmtPx(signal.ema233)}</b></span>
              {signal.confluence && signal.confluence.length > 0 && (
                <span className="trade-conf-chips" title={`Order-flow confirmations: ${signal.confluence.join(", ")}`}>
                  {signal.confluence.map((k) => (
                    <span key={k} className="trade-conf-chip">{k.toUpperCase()}</span>
                  ))}
                </span>
              )}
            </span>
          </button>
        ))}
      </div>
    </section>
  );
});
