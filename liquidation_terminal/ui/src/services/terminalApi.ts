// Every poll has a deadline covering BOTH headers and JSON decoding. A stalled
// request must not permanently occupy a loader's single-flight slot.
export async function fetchTerminal(input: string, init: RequestInit = {}, timeoutMs = 15_000) {
  const controller = new AbortController();
  const abort = () => controller.abort();
  if (init.signal?.aborted) abort();
  else init.signal?.addEventListener("abort", abort, { once: true });
  const timer = setTimeout(abort, timeoutMs);
  try {
    const response = await fetch(input, { ...init, signal: controller.signal });
    const payload = await response.json();
    if (!response.ok || !payload || typeof payload !== "object" || payload.ok !== true) {
      throw new Error(payload?.error || payload?.reason || `Terminal request failed (HTTP ${response.status})`);
    }
    return { ok: response.ok, status: response.status, json: async () => payload };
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
