import React, { useEffect, useState } from "react";
import { isEngineSnapshotFresh } from "../services/terminalApi";
import { ASSET_CLASS_BY_SYM } from "../types/terminal";
import { activeSignalTelemetry, derivePropFirmHud, formatPropFirmUsd, type SignalTelemetry } from "../utils/propFirmHud";

const percent = (value: number | null, decimals = 1) => value == null ? "—" : `${value.toFixed(decimals)}%`;

export function SignalAlphaPills({ sym, signal, showScore = true }: { sym: string; signal?: SignalTelemetry | null; showScore?: boolean }) {
  const symbol = sym.toUpperCase().replace(/\.(?:PI|P)$/i, "");
  const assetClass = ASSET_CLASS_BY_SYM[symbol] ?? ASSET_CLASS_BY_SYM[symbol.replace(/USDT$/, "")];
  const classLabel = { crypto: "Crypto", commodity: "Commodity", forex: "FX", index: "Index", equity: "Equity" }[assetClass] ?? "Unclassified";
  const score = signal?.physScore;
  const scoreAvailable = assetClass === "crypto" && Number.isInteger(score) && score >= 0 && score <= 5;
  const aPlus = signal?.convictionTier === "A+";
  const trap = signal?.legendBadges?.some((badge) => /\btrap\b/i.test(badge));
  if (!aPlus && !trap && !(showScore && scoreAvailable)) return null;
  return <span className="alpha-pills">
    {aPlus && <span className="alpha-pill is-action" title="Backend conviction; not an execution approval">{signal.legendAligned ? "Legend A+" : "A+"}</span>}
    {trap && <span className="alpha-pill is-trap">Legend Trap</span>}
    {showScore && scoreAvailable && <span className="alpha-pill" title="Crypto Physics score; distinct from the research HF_Score">{classLabel} Init {score}/5</span>}
  </span>;
}

function RoomMeter({ label, room, limit }: { label: string; room: number | null; limit: number | null }) {
  if (room == null || !limit) return null;
  const pct = Math.min(100, 100 * room / limit);
  return <meter aria-label={label} className={`propfirm-meter ${pct <= 25 ? "tone-down" : pct <= 60 ? "tone-warm" : "tone-up"}`} min={0} max={100} value={pct} />;
}

export function useTelemetryClock() {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 1_000);
    return () => window.clearInterval(timer);
  }, []);
  return Math.max(now, Date.now());
}

export function ExecutionHud({ engine, sym, detailed = false }: {
  engine: (Parameters<typeof derivePropFirmHud>[0] & { updated_at?: string; signal_telemetry?: SignalTelemetry[] }) | null;
  sym: string;
  detailed?: boolean;
}) {
  const currentTime = useTelemetryClock();
  const fresh = isEngineSnapshotFresh(engine?.updated_at, currentTime);
  const hud = derivePropFirmHud(engine, fresh);
  const active = fresh ? activeSignalTelemetry(engine?.signal_telemetry, sym, currentTime) : null;
  const title = hud.fundedNext ? "FundedNext P2" : "MT5 account";
  const positionCap = hud.positionLimit === 0 ? "uncapped" : hud.positionLimit ?? "—";
  const spread = hud.spreadRatio == null ? null : hud.spreadRatio * 100;
  const spreadLimit = hud.spreadLimit == null ? null : hud.spreadLimit * 100;
  const spreadState = spread == null ? (hud.positions === 0 ? "No open legs" : "Not measured")
    : spreadLimit == null ? "Gate unavailable" : spread <= spreadLimit ? "Within gate" : "Above gate";
  if (!hud.connected) return (
    <section
      className={`propfirm-strip is-unavailable ${detailed ? "is-detailed" : "propfirm-top-cards"}`}
      aria-label={detailed ? "Live account details" : "Live account and risk"}
    >
      <div className="propfirm-unavailable-msg">
        <span>Verified MT5 snapshot unavailable</span>
        {active && <SignalAlphaPills sym={sym} signal={active} />}
      </div>
    </section>
  );
  return (
    <section
      className={`propfirm-strip ${detailed ? "is-detailed" : "propfirm-top-cards"} ${active ? "has-alpha" : ""} ${hud.dailyHalted ? "is-warm" : ""}`}
      aria-label={detailed ? "Live account details" : "Live account and risk"}
    >
      <div className="propfirm-cell propfirm-kpi-card" title={hud.balance == null ? title : `Balance ${formatPropFirmUsd(hud.balance)}`}>
        <span className="propfirm-label">{title} · Equity</span>
        <strong>{formatPropFirmUsd(hud.equity)}</strong>
        <small>{hud.balance != null ? `Balance ${formatPropFirmUsd(hud.balance)}` : "Verified MT5"}</small>
      </div>
      <div className="propfirm-cell propfirm-kpi-card" title="Remaining · based on closed balance">
        <span className="propfirm-label">{hud.fundedNext ? "P2 target remaining" : "Profit target"}</span>
        <strong>{formatPropFirmUsd(hud.remaining)}</strong>
        <small>{hud.target == null ? "Not configured" : hud.remaining == null ? `+${formatPropFirmUsd(hud.target)} · baseline required` : `+${formatPropFirmUsd(hud.target)} · closed balance`}</small>
      </div>
      <div className="propfirm-cell propfirm-kpi-card" title={hud.dailyHalted ? "Entry halt" : "Engine daily loss room"}>
        <span className="propfirm-label">Daily loss room</span>
        <strong className={hud.dailyHalted ? "tone-down" : hud.dailyRoom != null ? "tone-up" : ""}>{formatPropFirmUsd(hud.dailyRoom)}</strong>
        <small>{hud.dailyHalted ? "Entry halt" : hud.dailyLimit == null ? "Not reported" : `Cap ${formatPropFirmUsd(hud.dailyLimit)}`}</small>
        <RoomMeter label="Daily loss limit remaining" room={hud.dailyRoom} limit={hud.dailyLimit} />
      </div>
      <div className="propfirm-cell propfirm-kpi-card">
        <span className="propfirm-label">Peak DD room</span>
        <strong className={hud.ddRoom != null && hud.ddRoom <= 1.0 ? "tone-warm" : ""}>{percent(hud.ddRoom, 2)}</strong>
        <small>{hud.ddLimit == null ? "Not reported" : `Engine limit ${percent(hud.ddLimit)}`}</small>
        <RoomMeter label="Engine drawdown limit remaining" room={hud.ddRoom} limit={hud.ddLimit} />
      </div>
      <div className="propfirm-cell propfirm-kpi-card">
        <span className="propfirm-label">Book risk</span>
        <strong>{formatPropFirmUsd(hud.bookRisk)}</strong>
        <small>{hud.bookLimit === 0 ? "No book cap" : hud.bookLimit == null ? "Cap not reported" : `Cap ${formatPropFirmUsd(hud.bookLimit)}`}{hud.positions != null ? ` · ${hud.positions}/${positionCap} pos` : ""}</small>
      </div>
      <div className="propfirm-cell propfirm-kpi-card">
        <span className="propfirm-label">Spread / SL · open legs</span>
        <strong className={spread == null ? "" : spreadLimit == null ? "" : spread <= spreadLimit ? "tone-up" : "tone-down"}>{percent(spread)}</strong>
        <small>{spreadState}{spreadLimit == null ? "" : ` · ${percent(spreadLimit, 0)} cap`}</small>
      </div>
      {active && <div className="propfirm-cell propfirm-kpi-card propfirm-alpha">
        <span className="propfirm-label">{sym} · confirmed alpha</span>
        <SignalAlphaPills sym={sym} signal={active} />
      </div>}
    </section>
  );
}
