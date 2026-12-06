// Exchanges send absolute sizes at exact price levels. Aggregate *after*
// applying deltas, otherwise deleting one price erases its whole display bin.
export class RealtimeBook {
  private levels = new Map<string, { side: "buy" | "sell"; price: number; usd: number }>();

  update(bids: unknown[][], asks: unknown[][], multiplier = 1, snapshot = true) {
    if (snapshot) this.levels.clear();
    if (!Number.isFinite(multiplier) || multiplier <= 0) return;
    for (const [side, rows] of [["buy", bids], ["sell", asks]] as const) {
      for (const row of rows) {
        const price = Number(row[0]);
        const size = Number(row[1]);
        if (!Number.isFinite(price) || price <= 0 || !Number.isFinite(size) || size < 0) continue;
        const key = `${side}:${price}`;
        if (size === 0) this.levels.delete(key);
        else this.levels.set(key, { side, price, usd: price * size * multiplier });
      }
    }
  }

  buckets(bin: (price: number) => number): Map<string, number> {
    const result = new Map<string, number>();
    for (const { side, price, usd } of this.levels.values()) {
      const key = `${side}:${bin(price)}`;
      result.set(key, (result.get(key) || 0) + usd);
    }
    return result;
  }
}

export function isNewAggregateTrade(id: number, timeMs: number, lastId: number, lastTimeMs: number): boolean {
  if (!Number.isFinite(timeMs) || timeMs <= 0) return false;
  return id > 0 && lastId > 0 ? id > lastId : timeMs >= lastTimeMs;
}

export function visionWsSymbol(bsymLower: string): string {
  const s = String(bsymLower || "").toLowerCase();
  if (s === "xauusdt") return "paxgusdt";
  if (s.startsWith("1000") && s.length > 8) return s.slice(4);
  return s;
}

export function spotFallbackPriceScale(
  bsymLower: string,
  vsymLower: string,
  usingSpotFallback: boolean,
): { pxMult: number; qtyMult: number } {
  if (!usingSpotFallback) return { pxMult: 1, qtyMult: 1 };
  const b = String(bsymLower || "").toLowerCase();
  const v = String(vsymLower || "").toLowerCase();
  if (b.startsWith("1000") && b.length > 8 && !v.startsWith("1000")) {
    return { pxMult: 1000, qtyMult: 0.001 };
  }
  return { pxMult: 1, qtyMult: 1 };
}

export function scaleDepthLevels(rows: unknown[][], pxMult: number, qtyMult: number): [number, number][] {
  if (pxMult === 1 && qtyMult === 1) return rows as [number, number][];
  const out: [number, number][] = [];
  for (const row of rows) {
    if (!Array.isArray(row) || row.length < 2) continue;
    const px = Number(row[0]);
    const qty = Number(row[1]);
    if (!Number.isFinite(px) || !Number.isFinite(qty)) continue;
    out.push([px * pxMult, qty * qtyMult]);
  }
  return out;
}

