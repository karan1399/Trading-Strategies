export type BubbleScaleMode = "sqrt" | "linear" | "log";
export type BubbleTag = "ABSORBED" | "SWEEP" | "BATTLE" | "BLOCK";

export interface BubbleRawTrade {
  id: string;
  tsSec: number;
  price: number;
  usd: number;
  side: "buy" | "sell";
  exchange: string;
  zScore?: number;
  clipMult?: number;
  ticksCount?: number;
  depthUsd?: number;
  tag?: string;
}

export interface BubbleWallRef {
  price: number;
  side: string;
  usd: number;
  remainingUsd?: number;
  isOpen?: boolean;
}

export interface ChartTradeBubble {
  id: string;
  tsSec: number;
  barTime: number;
  price: number;
  totalUsd: number;
  buyUsd: number;
  sellUsd: number;
  netDeltaUsd: number;
  buyShare: number;
  side: "buy" | "sell";
  fillCount: number;
  maxClipUsd: number;
  zScore: number;
  clipMult: number;
  depthUsd: number;
  wallPrice: number | null;
  wallUsd: number;
  venues: string[];
  tag: BubbleTag;
  radiusPx: number;
}

export interface BubbleScaleAnchors {
  floorUsd: number;
  loRef: number;
  hiRef: number;
  p50Usd: number;
  p90Usd: number;
  maxUsd: number;
  logMed: number;
  logMad: number;
}

export interface BuildTradeBubblesOpts {
  tfSec: number;
  firstBarSec: number;
  lastBarSec: number;
  minUsd: number;
  exchangeFilter?: string;
  priceStep?: number;
  curAtr?: number | null;
  barW?: number;
  scaleMode?: BubbleScaleMode;
  maxBubbles?: number;
}

export function percentileSorted(sortedAsc: number[], q: number): number {
  if (!sortedAsc.length) return 0;
  if (sortedAsc.length === 1) return sortedAsc[0];
  const clampedQ = Math.max(0, Math.min(1, q));
  const idx = clampedQ * (sortedAsc.length - 1);
  const lo = Math.floor(idx);
  const hi = Math.min(sortedAsc.length - 1, lo + 1);
  const frac = idx - lo;
  return sortedAsc[lo] * (1 - frac) + sortedAsc[hi] * frac;
}

export function computeBubbleAnchors(totals: number[], minUsd: number): BubbleScaleAnchors {
  const floorUsd = Math.max(10_000, Number.isFinite(minUsd) && minUsd > 0 ? minUsd : 25_000);
  const valid = totals.filter((v) => Number.isFinite(v) && v > 0).sort((a, b) => a - b);
  if (!valid.length) {
    return {
      floorUsd,
      loRef: floorUsd * 0.4,
      hiRef: floorUsd * 18,
      p50Usd: floorUsd,
      p90Usd: floorUsd * 4,
      maxUsd: floorUsd * 4,
      logMed: Math.log(floorUsd),
      logMad: 0.55,
    };
  }
  const p50Usd = percentileSorted(valid, 0.5);
  const p90Usd = percentileSorted(valid, 0.9);
  const maxUsd = valid[valid.length - 1];
  // Anchor ceiling both to session tail (p90 * 2.2) AND a cross-session structural floor (floor * 18)
  // so small-session prints never blow up into fake mega-whale bubbles while true multi-M sweeps stand out.
  const hiRef = Math.max(
    floorUsd * 18,
    Math.min(maxUsd * 0.96, Math.max(p90Usd * 2.2, floorUsd * 18)),
  );
  const loRef = Math.min(floorUsd * 0.4, valid[0] * 0.6);

  const logs = valid.map((v) => Math.log(Math.max(1, v))).sort((a, b) => a - b);
  const logMed = percentileSorted(logs, 0.5);
  const absDevs = logs.map((l) => Math.abs(l - logMed)).sort((a, b) => a - b);
  const logMad = Math.max(0.32, percentileSorted(absDevs, 0.5));

  return { floorUsd, loRef, hiRef, p50Usd, p90Usd, maxUsd, logMed, logMad };
}

export function computeBubbleRadius(
  usd: number,
  anchors: BubbleScaleAnchors,
  scaleMode: BubbleScaleMode = "sqrt",
  barW: number = 14,
): number {
  const safeUsd = Math.max(0, Number(usd) || 0);
  const span = Math.max(1, anchors.hiRef - anchors.loRef);
  const u = Math.max(0, Math.min(1, (safeUsd - anchors.loRef) / span));

  let t: number;
  if (scaleMode === "linear") {
    t = Math.pow(u, 0.92);
  } else if (scaleMode === "log") {
    const step = Math.max(5_000, anchors.floorUsd * 0.45);
    const num = Math.log1p(Math.max(0, safeUsd - anchors.loRef) / step);
    const den = Math.max(1e-6, Math.log1p(span / step));
    t = Math.max(0, Math.min(1, num / den));
  } else {
    // True perceptual area scaling: area = pi * r^2 grows proportionally with USD notional
    t = Math.sqrt(u);
  }

  const rMin = 4.2;
  const rMax = 34.0;
  const zoomScale = barW < 4 ? 0.65 : barW < 7 ? 0.80 : barW < 11 ? 0.92 : 1.0;
  return Math.max(3.6, Number(((rMin + (rMax - rMin) * t) * zoomScale).toFixed(2)));
}

export function normalizeRawBubblePrints(
  largeTrades: ReadonlyArray<{
    id?: string;
    ts: number;
    price: number;
    usd: number;
    side: "buy" | "sell";
    exchange?: string;
  }> | null | undefined,
  deepTrades: ReadonlyArray<{
    id?: string;
    t: number;
    sym?: string;
    venue?: string;
    side: "buy" | "sell";
    price: number;
    usd: number;
    zScore?: number;
    clipMult?: number;
    ticksCount?: number;
    depthUsd?: number;
    tag?: string;
  }> | null | undefined,
  sym: string,
): BubbleRawTrade[] {
  const out: BubbleRawTrade[] = [];
  const symClean = (sym || "").toUpperCase().replace(/USDT$/, "");

  const deepNormalized: BubbleRawTrade[] = [];
  for (const dt of deepTrades || []) {
    if (!dt || !(dt.price > 0) || !(dt.usd > 0)) continue;
    const dSym = (dt.sym || symClean).toUpperCase().replace(/USDT$/, "");
    if (symClean && dSym && dSym !== symClean) continue;
    const tsSec = dt.t > 1_000_000_000_000 ? Math.round(dt.t / 1000) : Math.round(dt.t);
    if (!(tsSec > 0)) continue;
    deepNormalized.push({
      id: String(dt.id || `dt:${tsSec}:${dt.price}:${dt.usd}`),
      tsSec,
      price: Number(dt.price),
      usd: Number(dt.usd),
      side: dt.side === "sell" ? "sell" : "buy",
      exchange: String(dt.venue || "multi"),
      zScore: Number.isFinite(dt.zScore) ? Number(dt.zScore) : undefined,
      clipMult: Number.isFinite(dt.clipMult) ? Number(dt.clipMult) : undefined,
      ticksCount: Number.isFinite(dt.ticksCount) ? Number(dt.ticksCount) : undefined,
      depthUsd: Number.isFinite(dt.depthUsd) ? Number(dt.depthUsd) : undefined,
      tag: dt.tag ? String(dt.tag).toUpperCase() : undefined,
    });
  }

  // Prefer richer DeepTrade metadata when CoinGlass largeOrder overlaps within +-5s, 15bps, and 35% notional
  out.push(...deepNormalized);
  const seenIds = new Set(out.map((x) => x.id));

  for (const lt of largeTrades || []) {
    if (!lt || !(lt.price > 0) || !(lt.usd > 0)) continue;
    const tsSec = lt.ts > 1_000_000_000_000 ? Math.round(lt.ts / 1000) : Math.round(lt.ts);
    if (!(tsSec > 0)) continue;
    const id = String(lt.id || `lt:${tsSec}:${lt.price}:${lt.usd}`);
    if (seenIds.has(id)) continue;

    const dupOfDeep = deepNormalized.some((d) =>
      d.side === lt.side &&
      Math.abs(d.tsSec - tsSec) <= 5 &&
      Math.abs(d.price - lt.price) / Math.max(d.price, 1e-9) <= 0.0015 &&
      Math.min(d.usd, lt.usd) / Math.max(d.usd, lt.usd, 1) >= 0.65,
    );
    if (dupOfDeep) continue;

    seenIds.add(id);
    out.push({
      id,
      tsSec,
      price: Number(lt.price),
      usd: Number(lt.usd),
      side: lt.side === "sell" ? "sell" : "buy",
      exchange: String(lt.exchange || "Binance"),
    });
  }

  return out;
}

export function buildChartTradeBubbles(
  rawPrints: ReadonlyArray<BubbleRawTrade>,
  walls: ReadonlyArray<BubbleWallRef> | null | undefined,
  opts: BuildTradeBubblesOpts,
): ChartTradeBubble[] {
  const tfSec = Math.max(60, Math.round(opts.tfSec || 900));
  const minUsd = Math.max(10_000, Number(opts.minUsd || 25_000));
  const exFilter = (opts.exchangeFilter || "all").toLowerCase().trim();
  const maxBubbles = Math.max(20, opts.maxBubbles ?? 220);

  // Cluster prints inside up to 3 sub-slices on >=15m timeframes so intra-bar sweep peaks and troughs stay distinct
  const subStepSec = tfSec >= 900 ? Math.max(300, Math.round(tfSec / 3)) : tfSec;

  interface MutableCluster {
    id: string;
    barTime: number;
    sumUsdPx: number;
    sumUsdTs: number;
    buyUsd: number;
    sellUsd: number;
    totalUsd: number;
    fillCount: number;
    maxClipUsd: number;
    maxZ: number;
    maxClipMult: number;
    maxTicks: number;
    maxDepthUsd: number;
    hasAbsTag: boolean;
    hasSweepTag: boolean;
    venues: Set<string>;
  }

  const buckets = new Map<string, MutableCluster>();

  for (const tr of rawPrints) {
    if (!tr || !(tr.price > 0) || !(tr.usd > 0) || !(tr.tsSec > 0)) continue;
    if (tr.tsSec < opts.firstBarSec - tfSec || tr.tsSec > opts.lastBarSec + tfSec * 2) continue;
    const exLower = (tr.exchange || "").toLowerCase();
    if (exFilter !== "all" && !exLower.includes(exFilter)) continue;

    // Bin price adaptively around ATR & tick step so nearby tape spam aggregates into clean clusters
    const priceBin = Math.max(
      (opts.priceStep || 0) * 4,
      (opts.curAtr || 0) * 0.24,
      tr.price * 0.0008,
      1e-8,
    );
    const barTime = Math.floor(tr.tsSec / tfSec) * tfSec;
    const sliceBucket = Math.floor(tr.tsSec / subStepSec) * subStepSec;
    const pxBucket = Math.round(tr.price / priceBin);
    const key = `${sliceBucket}:${pxBucket}`;

    let cl = buckets.get(key);
    if (!cl) {
      cl = {
        id: `cb:${key}`,
        barTime,
        sumUsdPx: 0,
        sumUsdTs: 0,
        buyUsd: 0,
        sellUsd: 0,
        totalUsd: 0,
        fillCount: 0,
        maxClipUsd: 0,
        maxZ: 0,
        maxClipMult: 0,
        maxTicks: 0,
        maxDepthUsd: 0,
        hasAbsTag: false,
        hasSweepTag: false,
        venues: new Set<string>(),
      };
      buckets.set(key, cl);
    }

    cl.sumUsdPx += tr.price * tr.usd;
    cl.sumUsdTs += tr.tsSec * tr.usd;
    if (tr.side === "buy") cl.buyUsd += tr.usd;
    else cl.sellUsd += tr.usd;
    cl.totalUsd += tr.usd;
    cl.fillCount += 1;
    if (tr.usd > cl.maxClipUsd) cl.maxClipUsd = tr.usd;
    if ((tr.zScore ?? 0) > cl.maxZ) cl.maxZ = tr.zScore ?? 0;
    if ((tr.clipMult ?? 0) > cl.maxClipMult) cl.maxClipMult = tr.clipMult ?? 0;
    if ((tr.ticksCount ?? 0) > cl.maxTicks) cl.maxTicks = tr.ticksCount ?? 0;
    if ((tr.depthUsd ?? 0) > cl.maxDepthUsd) cl.maxDepthUsd = tr.depthUsd ?? 0;
    if (tr.tag === "ABSORBED") cl.hasAbsTag = true;
    if (tr.tag === "SWEEP") cl.hasSweepTag = true;
    if (tr.exchange) cl.venues.add(tr.exchange);
  }

  const preFiltered: MutableCluster[] = [];
  for (const cl of buckets.values()) {
    if (cl.totalUsd >= minUsd) preFiltered.push(cl);
  }
  if (!preFiltered.length) return [];

  // Keep top clusters by USD + most recent if total exceeds maxBubbles so mega prints and forming bar prints both survive
  let working = preFiltered;
  if (working.length > maxBubbles) {
    const newest = [...working].sort((a, b) => (b.sumUsdTs / b.totalUsd) - (a.sumUsdTs / a.totalUsd)).slice(0, Math.ceil(maxBubbles * 0.55));
    const biggest = [...working].sort((a, b) => b.totalUsd - a.totalUsd).slice(0, Math.ceil(maxBubbles * 0.55));
    const keepIds = new Set<string>();
    working = [];
    for (const item of [...newest, ...biggest]) {
      if (keepIds.has(item.id)) continue;
      keepIds.add(item.id);
      working.push(item);
      if (working.length >= maxBubbles) break;
    }
  }

  const anchors = computeBubbleAnchors(working.map((c) => c.totalUsd), minUsd);
  const validWalls = (walls || []).filter((w) => w && w.price > 0 && (w.remainingUsd ?? w.usd) > 0);
  const scaleMode = opts.scaleMode || "sqrt";
  const barW = opts.barW ?? 14;

  const bubbles: ChartTradeBubble[] = working.map((cl) => {
    const avgPx = cl.sumUsdPx / Math.max(cl.totalUsd, 1e-9);
    const avgTs = Math.round(cl.sumUsdTs / Math.max(cl.totalUsd, 1e-9));
    const netDeltaUsd = cl.buyUsd - cl.sellUsd;
    const buyShare = cl.buyUsd / Math.max(cl.totalUsd, 1e-9);
    const domSide: "buy" | "sell" = netDeltaUsd >= 0 ? "buy" : "sell";
    const minorShare = Math.min(buyShare, 1 - buyShare);

    // Match resting Bookmap/Liq liquidity walls within tight microstructure proximity (0.28% or ~0.35 ATR)
    const wallTol = Math.max((opts.priceStep || 0) * 5, (opts.curAtr || 0) * 0.35, avgPx * 0.0028);
    let bestWall: BubbleWallRef | null = null;
    let bestWallDist = wallTol;
    for (const w of validWalls) {
      const dist = Math.abs(w.price - avgPx);
      const wUsd = w.remainingUsd ?? w.usd;
      if (dist <= bestWallDist && (!bestWall || wUsd > (bestWall.remainingUsd ?? bestWall.usd) || dist < bestWallDist * 0.6)) {
        bestWallDist = dist;
        bestWall = w;
      }
    }
    const wallUsd = bestWall ? (bestWall.remainingUsd ?? bestWall.usd) : 0;

    // Derive empirical log-MAD cluster Z-score when live deep-trade metadata wasn't attached
    const zEmp = (Math.log(Math.max(1, cl.totalUsd)) - anchors.logMed) / (1.4826 * anchors.logMad);
    const zScore = Number(Math.max(cl.maxZ, zEmp).toFixed(2));

    let tag: BubbleTag = "BLOCK";
    if (cl.hasAbsTag || (bestWall !== null && wallUsd >= minUsd * 2 && cl.totalUsd >= minUsd * 1.5)) {
      tag = "ABSORBED";
    } else if (minorShare >= 0.28 && cl.totalUsd >= anchors.p50Usd * 1.15) {
      tag = "BATTLE";
    } else if (cl.hasSweepTag || cl.maxTicks >= 8 || (minorShare <= 0.14 && (zScore >= 1.8 || cl.totalUsd >= anchors.p50Usd))) {
      tag = "SWEEP";
    }

    const radiusPx = computeBubbleRadius(cl.totalUsd, anchors, scaleMode, barW);

    return {
      id: cl.id,
      tsSec: avgTs,
      barTime: cl.barTime,
      price: Number(avgPx.toFixed(6)),
      totalUsd: Math.round(cl.totalUsd),
      buyUsd: Math.round(cl.buyUsd),
      sellUsd: Math.round(cl.sellUsd),
      netDeltaUsd: Math.round(netDeltaUsd),
      buyShare: Number(buyShare.toFixed(4)),
      side: domSide,
      fillCount: cl.fillCount,
      maxClipUsd: Math.round(cl.maxClipUsd),
      zScore,
      clipMult: Number(cl.maxClipMult.toFixed(1)),
      depthUsd: Math.round(Math.max(cl.maxDepthUsd, wallUsd)),
      wallPrice: bestWall ? bestWall.price : null,
      wallUsd: Math.round(wallUsd),
      venues: Array.from(cl.venues).slice(0, 4),
      tag,
      radiusPx,
    };
  });

  // Sort smaller first so mega high-conviction institutional bubbles & battle halos render cleanly on top
  bubbles.sort((a, b) => a.radiusPx - b.radiusPx || a.tsSec - b.tsSec);
  return bubbles;
}
