import React, { useEffect, useState } from "react";
import { fetchTerminal, reportApiHealth } from "../services/terminalApi";
import { ensureInstitutionalBridged } from "../services/clientLiveBridge";

interface Evidence { publisher: string; url: string; publishedAt: string | null; reviewedAt: string; claim: string }
interface Entry { id: string; entity: string; chain: string; address: string; role: string; attribution: string; monitor: boolean; coverage: string; evidence: Evidence[]; explorerUrl: string }
interface Registry { entries: Entry[]; scope: string; interpretation: string; reviewedAt: string; researchGaps: { entity: string; status: string; reason: string; sourceUrl: string }[] }
interface Event { txid: string; direction: string; netSats: number; receivedSats: number; spentSats: number; confirmed: boolean; confirmations: number; blockTime: number | null; explorerUrl: string }
interface Snapshot { id: string; observedAt: number; provider: string; confirmedBalanceSats: number; mempoolDeltaSats: number; tipHeight: number; tipTime: number; degraded?: boolean; reason?: string; stale?: boolean; staleAgeSec?: number; events: Event[]; historyScope: string }

function btc(sats: number) { return Number.isSafeInteger(sats) ? `${(sats / 1e8).toLocaleString("en-US", { minimumFractionDigits: 8, maximumFractionDigits: 8 })} BTC` : "Unavailable"; }
function utc(seconds: number) { return new Date(seconds * 1000).toISOString().replace("T", " ").replace(".000Z", " UTC"); }
const linkClass = "text-cyan-300 underline underline-offset-2 break-all";

export function InstitutionalFlowsPanel() {
  const [catalog, setCatalog] = useState<Registry | null>(null);
  const [catalogError, setCatalogError] = useState("");
  const [id, setId] = useState("blackrock-ibit-btc");
  const [snapshot, setSnapshot] = useState<Snapshot | null>(null);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(false);
  const [retry, setRetry] = useState(0);
  const [now, setNow] = useState(Date.now());
  useEffect(() => {
    const controller = new AbortController();
    fetchTerminal("/api/liq/institutions", { signal: controller.signal }).then(r => r.json()).then(data => {
      if (!controller.signal.aborted) {
        if (!Array.isArray(data.entries) || !Array.isArray(data.researchGaps)) throw new Error("Invalid institutional registry");
        setCatalog(data); setCatalogError("");
      }
    }).catch(err => { if (!controller.signal.aborted) setCatalogError(err.message); });
    return () => controller.abort();
  }, [retry]);
  useEffect(() => () => { reportApiHealth("/api/liq/institutional-flows", undefined); }, []);
  const entry = catalog?.entries.find(e => e.id === id);
  useEffect(() => {
    setSnapshot(null); setError("");
    if (!entry?.monitor) { reportApiHealth("/api/liq/institutional-flows", undefined); setLoading(false); return; }
    const controller = new AbortController();
    let busy = false;
    const refresh = async () => {
      if (busy) return;
      busy = true; setLoading(true);
      try {
        if (entry.chain === "bitcoin" && entry.address) {
          await ensureInstitutionalBridged(entry.id, entry.address);
        }
        const response = await fetchTerminal(`/api/liq/institutional-flows?id=${encodeURIComponent(entry.id)}`, { signal: controller.signal }, 22_000);
        const data = await response.json();
        if (data.id !== entry.id || !Array.isArray(data.events) || !Number.isSafeInteger(data.confirmedBalanceSats) || !Number.isFinite(data.observedAt)) throw new Error("Invalid institutional chain snapshot");
        if (!controller.signal.aborted) { setSnapshot(data); setError(""); setNow(Date.now()); }
      } catch (err: any) {
        if (!controller.signal.aborted) setError(err.message || "Chain data unavailable");
      } finally {
        busy = false;
        if (!controller.signal.aborted) setLoading(false);
      }
    };
    void refresh();
    const timer = setInterval(() => { setNow(Date.now()); void refresh(); }, 60_000);
    return () => { controller.abort(); clearInterval(timer); };
  }, [entry?.id, entry?.monitor, retry]);
  const stale = snapshot && (snapshot.stale || now / 1000 - snapshot.observedAt > 120 || !!error);

  return <section id="institutionalFlowsSection" aria-label="Institutional evidence and flows" className="flex-1 min-h-0 overflow-y-auto overflow-x-hidden p-3 space-y-3 text-[11px] text-slate-300">
    <header className="flex justify-between gap-2 items-start">
      <div><h3 className="text-sm font-bold text-sky-100">Institutional evidence & flows</h3><p>Read-only research · selected addresses · BTC only</p></div>
      <button className="px-2 py-1 border border-sky-400/30 rounded disabled:opacity-50" disabled={loading} onClick={() => setRetry(v => v + 1)}>Refresh</button>
    </header>
    <p className="p-2 border border-amber-400/30 rounded text-amber-200">Transfers ≠ buys / sells. No trading inference. ETF and exchange custody assets are not corporate treasury.</p>
    {catalogError && <p role="alert">Registry unavailable: {catalogError}</p>}
    {!catalog && !catalogError && <p role="status">Loading evidence registry…</p>}
    {catalog && <>
      <label className="block">Public institution / address
        <select aria-label="Institutional address" value={id} onChange={e => setId(e.target.value)} className="w-full mt-1 p-2 bg-slate-900 border border-slate-600 rounded">
          {catalog.entries.map(e => <option key={e.id} value={e.id}>{e.entity} · {e.monitor ? "BTC flows" : "reference only"}</option>)}
        </select>
      </label>
      {entry && <>
        <div className="p-2 rounded border border-sky-400/20 space-y-1">
          <strong className="text-sky-100">{entry.entity}</strong>
          <p data-testid="institutional-attribution" className="text-amber-200">{entry.attribution.replaceAll("-", " ")}</p>
          <p>{entry.role}</p>
          <a href={entry.explorerUrl} target="_blank" rel="noreferrer" className={linkClass}>{entry.address}</a>
          <p>{entry.coverage}</p>
        </div>
        <details className="border border-slate-700 rounded p-2" open>
          <summary className="cursor-pointer text-sky-200">Attribution evidence · reviewed {catalog.reviewedAt}</summary>
          {entry.evidence.map(e => <div key={e.url} className="pt-2 space-y-1">
            <a href={e.url} target="_blank" rel="noreferrer" className={linkClass}>{e.publisher} — original source</a>
            <p>{e.claim}</p><p>Published: {e.publishedAt || "not stated"} · reviewed: {e.reviewedAt}</p>
          </div>)}
          <p className="mt-2 text-amber-200">Documentary attribution only; current control is not cryptographically verified.</p>
        </details>
        {!entry.monitor ? <p className="text-amber-200">Reference only — token contract, not a treasury wallet. No chain monitor for this entry.</p> : <>
          <p role="status" data-testid="institutional-chain-status" className={error || stale || snapshot?.degraded ? "text-amber-200" : "text-slate-300"}>
            {error ? `Chain data unavailable: ${error}` : loading ? "Fetching chain snapshot…" : snapshot ? stale ? "STALE — retained chain snapshot" : snapshot.degraded ? `DEGRADED — ${snapshot.reason}` : "Chain snapshot received — not a trade signal" : "No chain snapshot"}
          </p>
          {snapshot && <div data-testid="institutional-snapshot" className="space-y-2">
            <p className="text-sky-200">Confirmed address balance: {btc(snapshot.confirmedBalanceSats)}</p>
            <p>Mempool balance change: {btc(snapshot.mempoolDeltaSats)} (unconfirmed)</p>
            <p>Observed {utc(snapshot.observedAt)} · {snapshot.provider}</p>
            <p>Tip {snapshot.tipHeight.toLocaleString()} · {utc(snapshot.tipTime)}</p>
            <p className="text-amber-200">{snapshot.historyScope}</p>
            <p>Address net changes include fees and change outputs; mixed-input transactions cannot establish economic ownership. No USD valuation or entity-wide accumulation score.</p>
            <h4 className="font-bold">Recent address transfers</h4>
            {snapshot.events.length === 0 ? <p>No transactions returned in this snapshot (not a buy/sell conclusion).</p> : snapshot.events.map(e => <article key={e.txid} className="p-2 border border-slate-700 rounded space-y-1">
              <p className="font-bold">{e.direction.replaceAll("-", " ")} · net {btc(e.netSats)}</p>
              <p>{e.confirmed ? `${e.confirmations} confirmations · ${e.blockTime ? utc(e.blockTime) : "time unavailable"}` : "UNCONFIRMED — may be replaced / dropped"}</p>
              <p>To address {btc(e.receivedSats)} · from UTXOs {btc(e.spentSats)}</p>
              <a href={e.explorerUrl} target="_blank" rel="noreferrer" className={linkClass}>{e.txid.slice(0, 12)}… · transaction evidence</a>
              <p>Buy / sell: unknown</p>
            </article>)}
          </div>}
          {!snapshot && !loading && <p>Balance: unavailable · transfers: unavailable. Missing data is not zero activity.</p>}
        </>}
      </>}
      <details className="border border-slate-700 rounded p-2">
        <summary className="cursor-pointer text-sky-200">Research gaps / excluded entities</summary>
        {catalog.researchGaps.map(g => <div key={g.entity} className="pt-2"><strong>{g.entity} · {g.status.replaceAll("-", " ")}</strong><p>{g.reason}</p><a href={g.sourceUrl} target="_blank" rel="noreferrer" className={linkClass}>Source / unresolved evidence</a></div>)}
      </details>
      <p>{catalog.scope}</p>
      <p>Polling: 60 s while this panel is open. Server cache: 60 s; failed probes cool down for 15 s. External API access is required. No LLMQuant Data connection or execution permissions.</p>
    </>}
  </section>;
}
