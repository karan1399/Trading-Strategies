import React, { useState } from "react";
import { Activity, Bell, BellOff, ChevronRight, Clock3, Radio } from "lucide-react";
import { useShallow } from "zustand/react/shallow";
import { ensureAudioCtx, playBosSignalChime } from "../services/audioAlerts";
import { useTerminalStore } from "../store/terminalStore";
import { isFxSym } from "../types/terminal";
import { LiquidationSpike, SPIKE_BAR_SECONDS, SPIKE_SOURCES, TradeSpikeSignal } from "../utils/liquidationSpikeSignal";
import { fmtPx, fmtUsd } from "../utils/formatters";

const utcTime = new Intl.DateTimeFormat("en-GB", {
  timeZone: "UTC", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit",
});
function formatUtc(seconds: number) {
  return `${utcTime.format(seconds * 1000)} UTC`;
}

export const TradeSignalsPanel = React.memo(function TradeSignalsPanel({
  onInspect,
  onInspectWatch,
}: {
  onInspect: (signal: TradeSpikeSignal) => void;
  onInspectWatch?: (watch: LiquidationSpike) => void;
}) {
  const { sym, signals, watches, coverage, sound, setSound, replay } = useTerminalStore(useShallow((s) => ({
    sym: s.sym, signals: s.tradeSpikeSignals, watches: s.tradeSpikeWatches,
    coverage: s.tradeSpikeCoverage, sound: s.tradeSpikeSound, setSound: s.setTradeSpikeSound, replay: s.replayBarIdx >= 0,
  })));
  const [scope, setScope] = useState<"all" | "market">("all");
  const isAll = scope === "all";
  const rows = isAll ? signals : signals.filter((item) => item.sym === sym);
  const visibleWatches = isAll ? watches : watches.filter((item) => item.sym === sym);
  const SoundIcon = sound ? Bell : BellOff;
  const fxOnlySelected = !isAll && isFxSym(sym);
  const readyHeadline = coverage.total > 0
    ? `Scanning ${coverage.ready}/${coverage.total} markets`
    : "Initializing market scan";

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
      {visibleWatches.length > 0 && (
        <div className="trade-watches" aria-label="Pending setups">
          <div className="trade-watches-heading">
            <span>Pending watches ({visibleWatches.length})</span>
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
        <h3>Confirmed log ({rows.length})</h3>
        <label>
          <span className="sr-only">Signal log market filter</span>
          <select value={scope} onChange={(event) => setScope(event.target.value === "market" ? "market" : "all")}>
            <option value="all">All markets</option>
            <option value="market">{sym} only</option>
          </select>
        </label>
      </div>
      <div className="trade-log-list">
        {!rows.length && <div className="trade-log-empty">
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
        </div>}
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
