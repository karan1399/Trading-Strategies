import React from "react";
import { RefreshCw } from "lucide-react";
import { useShallow } from "zustand/react/shallow";
import { loadEntityFlow } from "../services/wsManager";
import { useTerminalStore } from "../store/terminalStore";
import { fmtPx, fmtUsd } from "../utils/formatters";

function fmtSigned(v: number | undefined | null): string {
  const n = Number(v || 0);
  if (!Number.isFinite(n) || Math.abs(n) < 1) return "$0";
  return `${n >= 0 ? "+" : ""}${fmtUsd(n)}`;
}

function fmtSignedInt(v: number | undefined | null): string {
  const n = Math.round(Number(v || 0));
  if (!Number.isFinite(n) || n === 0) return "0";
  return `${n > 0 ? "+" : ""}${n.toLocaleString()}`;
}

function statusBadgeStyle(status: string): string {
  switch (status) {
    case "PUSHING_UP":
      return "bg-[#00e5a8]/15 text-[#00e5a8] border-[#00e5a8]/35";
    case "PUSHING_DOWN":
      return "bg-[#ff5b7f]/15 text-[#ff8aa6] border-[#ff5b7f]/35";
    case "STOPPED_UP_PUSH":
    case "STOPPED_DOWN_PUSH":
      return "bg-rose-500/20 text-rose-200 border-rose-400/45";
    case "SLOWING_UP_PUSH":
    case "SLOWING_DOWN_PUSH":
    case "ABSORBING":
      return "bg-amber-500/18 text-amber-200 border-amber-400/40";
    default:
      return "bg-slate-400/12 text-[#9db0d1] border-white/15";
  }
}

export const EntityFlowSection: React.FC = () => {
  const s = useTerminalStore(
    useShallow((st) => ({
      sym: st.sym,
      pxDec: st.data?.priceDecimals,
      pxStep: st.data?.priceStep,
      data: st.entityFlowData,
      loading: st.entityFlowLoading,
    })),
  );

  const d = s.data;
  const cohorts = d?.cohorts || {};
  const agg = d?.aggTradesBuckets;
  const hl = d?.hlRecentEntities;
  const xv = d?.crossVenue;
  const cot = d?.cot;

  return (
    <div className="flex-1 min-h-0 overflow-y-auto px-2.5 py-2 space-y-2 text-[10px]">
      {!d && s.loading && (
        <div className="rounded-md border border-sky-400/15 bg-[#060913]/85 px-2.5 py-3 text-[#64789c] text-center">
          Scanning cohorts, aggTrades, HL wallets &amp; COT…
        </div>
      )}

      {d && !d.supported && (
        <div className="rounded-md border border-white/10 bg-[#060913]/85 px-2.5 py-3 text-[#9db0d1]">
          {d.reason || `Entity attribution is not available for ${d.sym}.`}
        </div>
      )}

      {d && d.supported && (
        <>
          {/* 1. Push vs Exhaustion Verdict */}
          <div className="rounded-md border border-sky-400/[0.14] bg-[#060913]/90 p-2 space-y-1.5">
            <div className="flex items-center justify-between gap-1.5">
              <span className={`px-1.5 py-0.5 rounded border font-mono text-[9px] font-bold tracking-wide ${statusBadgeStyle(d.pushStatus)}`}>
                {d.pushStatus.replace(/_/g, " ")}
              </span>
              <div className="flex items-center gap-1.5">
                <span className="font-mono text-[9px] text-[#9db0d1]">
                  Stop Risk <b className={d.stopConfidenceScore >= 60 ? "text-rose-300" : d.stopConfidenceScore >= 35 ? "text-amber-300" : "text-[#00e5a8]"}>{d.stopConfidenceScore}/100</b>
                </span>
                <button
                  onClick={() => void loadEntityFlow(true)}
                  disabled={s.loading}
                  title="Refresh entity flow"
                  className="p-1 rounded border border-white/10 text-[#9db0d1] hover:text-white hover:border-sky-400/40 disabled:opacity-40"
                >
                  <RefreshCw className={`w-3 h-3 ${s.loading ? "animate-spin" : ""}`} />
                </button>
              </div>
            </div>
            <div className="text-[10px] text-[#eef4ff] font-medium leading-snug">{d.dominantPusher}</div>
            <div className="grid grid-cols-1 gap-1 pt-0.5 border-t border-white/[0.06]">
              {d.stoppingSignals.map((sig) => (
                <div key={sig.id} className="flex items-start justify-between gap-2 text-[9px]">
                  <span className={sig.triggered ? "text-amber-300 font-semibold" : "text-[#64789c]"}>
                    {sig.triggered ? "●" : "○"} {sig.label} ({sig.weight}%)
                  </span>
                  <span className="font-mono text-right text-[#9db0d1] shrink-0 max-w-[54%] truncate" title={sig.detail}>
                    {sig.detail}
                  </span>
                </div>
              ))}
            </div>
          </div>

          {/* 2. Binance Futures Cohort Positioning & Microstructure */}
          <div className="rounded-md border border-sky-400/[0.10] bg-[#060913]/85 p-2 space-y-1.5">
            <div className="flex items-center justify-between text-[9px] uppercase tracking-wider text-[#64789c]">
              <span>Binance Cohorts {d.binanceSymbol ? `(${d.binanceSymbol})` : ""}</span>
              <span className="font-mono text-sky-300">{cohorts.oiQuadrant || "--"}</span>
            </div>
            <div className="grid grid-cols-3 gap-1 font-mono text-[9px]">
              <div className="rounded bg-white/[0.03] px-1.5 py-1">
                <div className="text-[#64789c]">TopPosR</div>
                <div className="text-[#eef4ff]">
                  {cohorts.topPosRatio ?? "--"}{" "}
                  <span className={(cohorts.topPosRatioDelta1h || 0) >= 0 ? "text-[#00e5a8]" : "text-[#ff8aa6]"}>
                    ({(cohorts.topPosRatioDelta1h || 0) >= 0 ? "+" : ""}{cohorts.topPosRatioDelta1h ?? 0})
                  </span>
                </div>
              </div>
              <div className="rounded bg-white/[0.03] px-1.5 py-1">
                <div className="text-[#64789c]">Retail GlbR</div>
                <div className="text-[#eef4ff]">
                  {cohorts.globalAccRatio ?? "--"}{" "}
                  <span className={(cohorts.globalRatioDelta1h || 0) >= 0 ? "text-[#00e5a8]" : "text-[#ff8aa6]"}>
                    ({(cohorts.globalRatioDelta1h || 0) >= 0 ? "+" : ""}{cohorts.globalRatioDelta1h ?? 0})
                  </span>
                </div>
              </div>
              <div className="rounded bg-white/[0.03] px-1.5 py-1">
                <div className="text-[#64789c]">1h OI Δ</div>
                <div className={(cohorts.oiDelta1hPct || 0) >= 0 ? "text-[#00e5a8]" : "text-[#ff8aa6]"}>
                  {(cohorts.oiDelta1hPct || 0) >= 0 ? "+" : ""}{cohorts.oiDelta1hPct ?? 0}%
                </div>
              </div>
              <div className="rounded bg-white/[0.03] px-1.5 py-1">
                <div className="text-[#64789c]">Taker B/S</div>
                <div className={(cohorts.takerBuySellRatio || 1) >= 1 ? "text-[#00e5a8]" : "text-[#ff8aa6]"}>
                  {cohorts.takerBuySellRatio ?? "--"}
                </div>
              </div>
              <div className="rounded bg-white/[0.03] px-1.5 py-1">
                <div className="text-[#64789c]">Kyle λ (bp/$M)</div>
                <div className="text-[#eef4ff]">
                  {cohorts.kyleLambdaRecentBpsPerM ?? "--"}
                  {cohorts.kyleImpactRatio != null ? ` (${cohorts.kyleImpactRatio}x)` : ""}
                </div>
              </div>
              <div className="rounded bg-white/[0.03] px-1.5 py-1">
                <div className="text-[#64789c]">VPIN</div>
                <div className="text-[#eef4ff]">{cohorts.vpinPct != null ? `${cohorts.vpinPct}%` : "--"}</div>
              </div>
            </div>

            {agg && agg.tradeCount > 0 && (
              <div className="pt-1 border-t border-white/[0.06] space-y-1">
                <div className="flex items-center justify-between text-[9px] text-[#64789c]">
                  <span>aggTrades ({agg.tradeCount} in {agg.windowMin}m)</span>
                  <span className="font-mono text-[#9db0d1]">
                    ≥$50k Share <b className="text-[#eef4ff]">{agg.whaleSharePct}%</b> · Net{" "}
                    <b className={agg.whaleNetUsd >= 0 ? "text-[#00e5a8]" : "text-[#ff8aa6]"}>{fmtSigned(agg.whaleNetUsd)}</b>
                  </span>
                </div>
                <div className="grid grid-cols-4 items-center gap-1 font-mono text-[8px] uppercase text-[#64789c]">
                  <span>Tier</span>
                  <span className="text-right">Buy</span>
                  <span className="text-right">Sell</span>
                  <span className="text-right">Net</span>
                </div>
                {agg.tiers.map((t) => (
                  <div key={t.key} className="grid grid-cols-4 items-center gap-1 font-mono text-[9px]">
                    <span className="text-[#9db0d1]">{t.label} ({t.count})</span>
                    <span className="text-[#00e5a8] text-right">{fmtUsd(t.buyUsd)}</span>
                    <span className="text-[#ff8aa6] text-right">{fmtUsd(t.sellUsd)}</span>
                    <span className={`text-right font-semibold ${t.netUsd >= 0 ? "text-[#00e5a8]" : "text-[#ff8aa6]"}`}>
                      {fmtSigned(t.netUsd)}
                    </span>
                  </div>
                ))}
              </div>
            )}
          </div>

          {/* 3. Hyperliquid On-Chain Trade Attribution */}
          {hl && (hl.buyers.length > 0 || hl.sellers.length > 0) && (
            <div className="rounded-md border border-sky-400/[0.10] bg-[#060913]/85 p-2 space-y-1.5">
              <div className="flex items-center justify-between text-[9px] uppercase tracking-wider text-[#64789c]">
                <span>HL On-Chain Tape ({hl.hlCoin || d.hlCoin})</span>
                <span className="font-mono text-[#9db0d1]">
                  {hl.uniqueWallets}w ({hl.namedWallets} named) · {fmtUsd(hl.totalUsd)}
                </span>
              </div>
              <div className="grid grid-cols-2 gap-1.5">
                <div className="space-y-0.5">
                  <div className="text-[9px] text-[#00e5a8] font-semibold">Top Net Buyers</div>
                  {hl.buyers.slice(0, 4).map((w) => (
                    <div key={`b-${w.address}`} className="flex items-center justify-between font-mono text-[9px] bg-white/[0.02] px-1 py-0.5 rounded">
                      <span className="truncate max-w-[90px] text-[#eef4ff]" title={`${w.address} · ${w.role}`}>
                        {w.alias}
                      </span>
                      <span className="text-[#00e5a8] shrink-0">+{fmtUsd(w.netUsd)}</span>
                    </div>
                  ))}
                </div>
                <div className="space-y-0.5">
                  <div className="text-[9px] text-[#ff8aa6] font-semibold">Top Net Sellers</div>
                  {hl.sellers.slice(0, 4).map((w) => (
                    <div key={`s-${w.address}`} className="flex items-center justify-between font-mono text-[9px] bg-white/[0.02] px-1 py-0.5 rounded">
                      <span className="truncate max-w-[90px] text-[#eef4ff]" title={`${w.address} · ${w.role}`}>
                        {w.alias}
                      </span>
                      <span className="text-[#ff8aa6] shrink-0">{fmtUsd(w.netUsd)}</span>
                    </div>
                  ))}
                </div>
              </div>
              {d.hlOpenPositions.length > 0 && (
                <div className="pt-1 border-t border-white/[0.06] space-y-0.5">
                  <div className="text-[9px] text-[#64789c]">Tracked Open Positions on {d.sym}</div>
                  {d.hlOpenPositions.slice(0, 4).map((p) => (
                    <div key={`${p.address}-${p.side}`} className="flex items-center justify-between font-mono text-[9px]">
                      <span className="text-[#eef4ff] truncate max-w-[120px]">{p.alias} ({p.tierTag})</span>
                      <span className={p.side === "long" ? "text-[#00e5a8]" : "text-[#ff8aa6]"}>
                        {p.side.toUpperCase()} {fmtUsd(p.usd)} @{fmtPx(p.entryPx, s.pxStep, s.pxDec)}
                      </span>
                    </div>
                  ))}
                </div>
              )}
            </div>
          )}

          {/* 4. Cross-Venue Basis (MT5 / COMEX / PAXG / ETF) */}
          {xv && xv.available && (
            <div className="rounded-md border border-sky-400/[0.10] bg-[#060913]/85 p-2 space-y-1">
              <div className="text-[9px] uppercase tracking-wider text-[#64789c]">Cross-Venue Institutional Basis</div>
              <div className="grid grid-cols-2 gap-1 font-mono text-[9px]">
                {xv.mt5SpotMid != null && (
                  <div className="rounded bg-white/[0.03] px-1.5 py-1">
                    <div className="text-[#64789c]">MT5 {xv.mt5Symbol || "Spot"} ({xv.mt5SpreadBps ?? 0}bp)</div>
                    <div className="text-[#eef4ff]">
                      {fmtPx(xv.mt5SpotMid, s.pxStep, s.pxDec)} ({xv.mt5BasisBps != null ? `${xv.mt5BasisBps >= 0 ? "+" : ""}${xv.mt5BasisBps}bp` : "--"})
                    </div>
                  </div>
                )}
                {xv.futuresPrice != null && (
                  <div className="rounded bg-white/[0.03] px-1.5 py-1">
                    <div className="text-[#64789c]">{xv.futuresSymbol || "Futures"}</div>
                    <div className="text-[#eef4ff]">
                      {fmtPx(xv.futuresPrice, s.pxStep, s.pxDec)} ({xv.comexBasisBps != null ? `${xv.comexBasisBps >= 0 ? "+" : ""}${xv.comexBasisBps}bp` : "--"})
                    </div>
                  </div>
                )}
                {xv.paxgPrice != null && (
                  <div className="rounded bg-white/[0.03] px-1.5 py-1">
                    <div className="text-[#64789c]">PAXG Spot</div>
                    <div className="text-[#eef4ff]">
                      {fmtPx(xv.paxgPrice, s.pxStep, s.pxDec)} ({xv.paxgBasisBps != null ? `${xv.paxgBasisBps >= 0 ? "+" : ""}${xv.paxgBasisBps}bp` : "--"})
                    </div>
                  </div>
                )}
                {xv.etfPrice != null && (
                  <div className="rounded bg-white/[0.03] px-1.5 py-1">
                    <div className="text-[#64789c]">{xv.etfSymbol || "ETF"} 5m Vol</div>
                    <div className="text-[#eef4ff]">
                      ${xv.etfPrice} · {xv.etf5mVol?.toLocaleString() ?? "--"} {xv.etfVolRatio != null ? `(${xv.etfVolRatio}x)` : ""}
                    </div>
                  </div>
                )}
              </div>
            </div>
          )}

          {/* 5. CFTC Disaggregated COT */}
          {cot && cot.available && cot.cohorts && (
            <div className="rounded-md border border-sky-400/[0.10] bg-[#060913]/85 p-2 space-y-1">
              <div className="flex items-center justify-between text-[9px]">
                <span className="uppercase tracking-wider text-[#64789c]">CFTC COT · {cot.contractLabel}</span>
                <span className="font-mono text-[#9db0d1]">{cot.reportDate} · Top4S {cot.top4NetShortPct}%</span>
              </div>
              <div className="text-[9px] font-mono text-sky-300">{cot.weeklyBias?.replace(/_/g, " ")}</div>
              <div className="grid grid-cols-4 items-center gap-1 font-mono text-[8px] uppercase text-[#64789c]">
                <span>Cohort</span>
                <span className="text-right">Net</span>
                <span className="text-right">1w Δ</span>
                <span className="text-right">OI L/S</span>
              </div>
              {cot.cohorts.map((c) => (
                <div key={c.name} className="grid grid-cols-4 items-center gap-1 font-mono text-[9px]">
                  <span className="text-[#9db0d1] truncate">{c.name}</span>
                  <span className="text-right text-[#eef4ff]">{c.net.toLocaleString()}</span>
                  <span className={`text-right ${c.weeklyNetChange >= 0 ? "text-[#00e5a8]" : "text-[#ff8aa6]"}`}>
                    {fmtSignedInt(c.weeklyNetChange)}
                  </span>
                  <span className="text-right text-[#64789c]">{c.pctOiLong}%/{c.pctOiShort}%</span>
                </div>
              ))}
            </div>
          )}
        </>
      )}
    </div>
  );
};
