// Transport health is separate from price WebSockets: a live quote does not
// prove that historical charts, analytics or tape APIs are available.
export interface ApiIssue { endpoint: string; message: string }
let issues: readonly ApiIssue[] = [];
const listeners = new Set<() => void>();
export const subscribeApiHealth = (listener: () => void) => { listeners.add(listener); return () => { listeners.delete(listener); }; };
export const getApiIssues = () => issues;
export function reportApiHealth(input: string, message?: string) {
  const endpoint = input.split("?", 1)[0];
  if (!endpoint.startsWith("/api/liq/")) return;
  if (issues.find((issue) => issue.endpoint === endpoint)?.message === message) return;
  issues = issues.filter((issue) => issue.endpoint !== endpoint);
  if (message) issues = [...issues, { endpoint, message }];
  for (const listener of listeners) listener();
}

const isIdempotentGet = (init: RequestInit) => !init.method || init.method.toUpperCase() === "GET";
const isTransientFetchError = (err: unknown) => err instanceof TypeError;

function sleepWithSignal(ms: number, signal: AbortSignal): Promise<void> {
  if (signal.aborted) return Promise.reject(signal.reason ?? new DOMException("Aborted", "AbortError"));
  return new Promise((resolve, reject) => {
    const t = setTimeout(() => {
      signal.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    const onAbort = () => {
      clearTimeout(t);
      reject(signal.reason ?? new DOMException("Aborted", "AbortError"));
    };
    signal.addEventListener("abort", onAbort, { once: true });
  });
}

// Every poll has a deadline covering BOTH headers and JSON decoding. A stalled
// request must not permanently occupy a loader's single-flight slot.
export async function fetchTerminal(input: string, init: RequestInit = {}, timeoutMs = 22_000, reportHealth = true) {
  const controller = new AbortController();
  const abort = () => controller.abort();
  if (init.signal?.aborted) abort();
  else init.signal?.addEventListener("abort", abort, { once: true });
  const timer = setTimeout(abort, timeoutMs);
  const allowRetry = isIdempotentGet(init);
  try {
    let response: Response;
    for (let attempt = 0; ; attempt++) {
      try {
        response = await fetch(input, { ...init, signal: controller.signal });
        break;
      } catch (err) {
        if (attempt === 0 && allowRetry && !controller.signal.aborted && isTransientFetchError(err)) {
          await sleepWithSignal(250, controller.signal);
          continue;
        }
        throw err;
      }
    }
    let payload: any;
    try {
      payload = await response.json();
    } catch (error) {
      if (controller.signal.aborted) throw error;
      throw new Error(`Terminal API returned a non-JSON response (HTTP ${response.status}). The server or preview proxy may be unavailable; check backend connectivity and retry.`);
    }
    if (!response.ok || !payload || typeof payload !== "object" || payload.ok !== true || (payload.available === false && payload.supported !== false && payload.sourceHealth)) {
      const status = Number(payload?.upstreamStatus || response.status || 500);
      throw new Error(payload?.error || payload?.reason || `Terminal request failed (HTTP ${status})`);
    }
    if (reportHealth) reportApiHealth(input, payload.stale ? "Cached response — upstream refresh unavailable" : payload.degraded ? (payload.reason || "Partial upstream coverage") : undefined);
    return { ok: response.ok, status: response.status, json: async () => payload };
  } catch (error: any) {
    // Selection changes cancel requests intentionally. Timeouts are failures.
    if (reportHealth && !init.signal?.aborted) reportApiHealth(input, error?.name === "AbortError" ? "API request timed out" : String(error?.message || error));
    throw error;
  } finally {
    clearTimeout(timer);
    init.signal?.removeEventListener("abort", abort);
  }
}

export interface ChartQuery {
  sym: string;
  tf: string;
  win: string;
  model: number;
  mode: string;
}

export function sameChartQuery(a: ChartQuery, b: ChartQuery): boolean {
  return a.sym === b.sym && a.tf === b.tf && a.win === b.win && a.model === b.model && a.mode === b.mode;
}

export function isEngineSnapshotFresh(updatedAt: unknown, now: number): boolean {
  const timestamp = typeof updatedAt === "string" ? Date.parse(updatedAt) : NaN;
  return Number.isFinite(timestamp) && timestamp <= now + 5_000 && now - timestamp <= 60_000;
}

export function shouldSyncBrowserZ2(writer: unknown, signalCount: number): boolean {
  return writer !== "backend" && signalCount > 0;
}
