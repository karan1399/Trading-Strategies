export interface WallRow {
  side: "short" | "long";
  tier: string;
  price: number;
  peak_usd: number;
  start_ts: number;
  end_ts: number;
  hit_ts: number | null;
  c0: number;
  hit_bar: number | null;
  start_utc: string;
  hit_utc: string | null;
  bars: number;
  time_to_hit_h: number;
  status: "ACTIVE" | "SWEPT";
  reaction: string;
  bounce_pct: number;
  cascade_pct: number;
  overshoot_pct: number;
  dist_pct: number;
  norm: number;
  is_major: boolean;
}

export interface LadderRow {
  price: number;
  bid: number;
  ask: number;
  delta: number;
  total: number;
}

export interface LadderPreview {
  rowCount: number;
  pocPrice: number | null;
  topRows: LadderRow[];
  botRows: LadderRow[];
}

export type FpClusterMode = "bid_ask" | "delta_profile" | "vol_delta" | "heat_ladder";
export type FpTickMult = 0 | 0.5 | 1 | 2 | 5 | 10;

export interface FpBarEntry {
  poc: number;
  vah?: number;
  val?: number;
  delta: number;
  deltaPct?: number;
  minDelta?: number;
  maxDelta?: number;
  cumDelta?: number;
  vol: number;
  zeroTop: boolean;
  zeroBot: boolean;
  unfinishedTop?: boolean;
  unfinishedBot?: boolean;
  buyImbPrices?: number[];
  sellImbPrices?: number[];
  stackedBuy?: [number, number, number][];
  stackedSell?: [number, number, number][];
  rows: [number, number, number][];
}

export interface FpSignal {
  i: number;
  t: "fin" | "trap" | "abs" | "exh" | "div" | "sdiv" | "lqb" | "lqr" | "krj" | "ofb";
  typeName: string;
  short: string;
  side: "buy" | "sell";
  ts: number;
  isClosed?: boolean;
  causalConfirmTs?: number;
  confirmTs1h?: number;
  confirmClose?: number;
  utc: string;
  price: number;
  close: number;
  deltaPct: number;
  title: string;
  detail: string;
  printStr?: string;
  zeroSide?: "bid" | "ask";
  ema233Aligned?: boolean;
  ema89Aligned?: boolean;
  htfAligned?: boolean;
  grade?: "A+" | "A" | "B" | string;
  probability?: number;
  expectedR?: number;
  vwapZ?: number;
  liqUsd?: number;
  liqZ?: number;
  longLiqZ?: number;
  shortLiqZ?: number;
  longLiqZNeg?: number;
  shortLiqZNeg?: number;
  spikeTs?: number;
  spikeUtc?: string;
  watchLevel?: number;
  invalidationLevel?: number;
  retestEntry?: number;
  sl?: number;
  tpVwap?: number;
  tp2r?: number;
  beLevel?: number;
  trailRule?: string;
  linesHit?: string[];
  rsi14?: number;
  volRatio?: number;
  barsToBos?: number;
  setupMode?: string;
  signalTf?: string;
  qvolZ?: number;
  zWindow?: number;
  liqSource?: string;
  wallMatch?: { price: number; peakUsd: number; side: string } | null;
  ladder?: LadderPreview | null;
  fwd4Pct: number | null;
  fwd12Pct: number | null;
  fav12Pct: number | null;
  adv12Pct: number | null;
  prevTs?: number;
  prevPrice?: number;
  confirmTs?: number;
  confirmBar?: number;
  confirmBars?: number;
  zoneLow?: number;
  zoneHigh?: number;
}

export interface ActiveBosWatch {
  sym?: string;
  t?: "lqb" | "lqr" | "krj" | "ofb";
  tf?: string;
  side: "buy" | "sell";
  grade: "A+" | "A" | "B" | string;
  probability?: number;
  expectedR?: number;
  setupMode?: string;
  beLevel?: number;
  trailRule?: string;
  linesHit?: string[];
  rsi14?: number;
  volRatio?: number;
  zWindow?: number;
  qvolZ?: number;
  spikeTs: number;
  spikeUtc: string;
  watchLevel: number;
  invalidationLevel: number;
  spikeHigh: number;
  spikeLow: number;
  formingClose: number;
  formingHigh: number;
  formingLow: number;
  formingBreaksWatch: boolean;
  vwap: number;
  vwapZ: number;
  liqUsd: number;
  liqZ: number;
  longLiqZ?: number;
  shortLiqZ?: number;
  longLiqZNeg?: number;
  shortLiqZNeg?: number;
  barsElapsed: number;
  barsRemaining: number;
  estRetestEntry: number;
  estSl: number;
  estTp2r: number;
  estTpVwap: number;
  ema89Aligned: boolean;
  htfAligned: boolean;
}

export interface BosRadarPayload {
  ok: boolean;
  tf: string;
  window: string;
  scanned: number;
  watches: ActiveBosWatch[];
  confirmed: (FpSignal & { sym: string; tf: string })[];
  ts: number;
}

export interface SignalStudyMetric {
  type: string;
  name: string;
  short: string;
  desc: string;
  count: number;
  buyCount: number;
  sellCount: number;
  win4Pct: number | null;
  win12Pct: number | null;
  avgRet4Pct: number | null;
  avgRet12Pct: number | null;
  avgFavPct: number | null;
  avgAdvPct: number | null;
  wallAligned: number;
}

export interface LiqTapeEvent {
  t: number;
  sym: string;
  venue: string;
  side: "long" | "short";
  price: number;
  qty: number;
  usd: number;
  isBig?: boolean;
}

export interface DeepTradeEvent {
  id: string;
  t: number;
  sym: string;
  venue: string;
  side: "buy" | "sell";
  passiveSide: "buy" | "sell";
  price: number;
  qty: number;
  usd: number;
  clipMult: number;
  zScore: number;
  pctRank: number;
  ticksCount: number;
  spanBps: number;
  impactScore: number;
  instTier: "MEGA" | "WHALE" | "INST" | string;
  depthUsd: number;
  tag: "ABSORBED" | "SWEEP" | "BLOCK" | string;
}

export interface DeepTradesPayload {
  ok: boolean;
  sym: string;
  count: number;
  buyUsd: number;
  sellUsd: number;
  effectiveMinUsd: number;
  medianFillUsd: number;
  p95FillUsd: number;
  p99FillUsd: number;
  venues: Record<string, number>;
  events: DeepTradeEvent[];
  generatedAt: number;
}

export interface QuantCandidateEval {
  ok: boolean;
  side: "long" | "short";
  entry: number;
  sl: number;
  tp: number;
  rawR: number;
  effR: number;
  pFill8h: number;
  pFill24h: number;
  pWinZeroDrift: number;
  pWinDrifted: number;
  pWinBootstrap: number;
  bsFill24h: number;
  pWinBlend: number;
  evR: number;
  fillAdjEvR: number;
  verdict: "PASS" | "CONDITIONAL" | "REJECT" | string;
  failReasons: string[];
}

export interface QuantTelemetryPayload {
  ok: boolean;
  sym: string;
  assetClass: "forex" | "crypto_tradfi" | string;
  tf: string;
  window: string;
  spotPrice: number;
  priceDecimals: number;
  volatility: {
    sigmaCcBarPct: number;
    sigmaParkinsonBarPct: number;
    sigmaGkBarPct: number;
    ewmaBarPct: number;
    gjrGarchBarPct: number;
    effBarVolPct: number;
    annVolPct: number;
    volRatio1d7d: number;
    atrPercentile60: number;
    excessKurtosis: number;
    skewness: number;
    gjrParams?: { alpha: number; gamma: number; beta: number; fitted: boolean };
    tradingDaysBasis: number;
  };
  regime: {
    label: string;
    hurst: number | null;
    vr4: number | null;
    vr4Z: number | null;
    vr16: number | null;
    vr16Z: number | null;
    ouHalfLife: { theta: number | null; halfLifeBars: number | null; halfLifeHours: number | null; stationary: boolean };
    vwap: number;
    vwapZScore: number;
  };
  microstructure: {
    kyleLambdaBpsPer100k: number;
    rollSpreadBps: number;
    quotedSpreadBps: number;
    vpinToxicity: number;
    vpinRegime: string;
    avellanedaStoikov: {
      reservationPrice: number;
      optimalHalfOffsetBps: number;
      optimalPassiveBid: number;
      optimalPassiveAsk: number;
      gamma: number;
      kappa: number;
      inventoryQ: number;
    };
  };
  candidates: {
    long: QuantCandidateEval;
    short: QuantCandidateEval;
    preferredSide?: "long" | "short";
  };
  fxMacro: {
    supported: boolean;
    betas: { betaDxy: number | null; betaUs10y: number | null; betaVix: number | null; sampleBars: number };
    pair?: string;
    policyRateBasePct?: number | null;
    policyRateQuotePct?: number | null;
    policyDiffPct?: number | null;
    carryToVol?: number | null;
    mt5SwapLong?: number | null;
    mt5SwapShort?: number | null;
    cmeBasisBps?: number | null;
    triArbResidualBps?: number | null;
    cot?: {
      contract: string;
      asOf: string;
      openInterest: number;
      levFundsNet: number | null;
      levFundsChgWk: number | null;
      levFundsZ3y: number | null;
      assetMgrNet: number | null;
      assetMgrZ3y: number | null;
      noncommNet: number | null;
      noncommZ3y: number | null;
      derived?: boolean;
      source: string;
    } | null;
  };
  sizing: {
    var95BarPct: number;
    cvar99BarPct: number;
    halfKellyPct: number;
    recommendedRiskUsd: number;
    bookCapUsd: number;
    equityUsd: number;
  };
  computeMs: number;
  generatedAt: number;
}

export interface IcebergOrderEvent {
  id: string;
  sym: string;
  venue: string;
  side: "buy" | "sell";
  price: number;
  bucketPrice: number;
  totalUsd: number;
  totalQty: number;
  fills: number;
  avgClipUsd: number;
  maxClipUsd: number;
  cv: number;
  depthUsd: number;
  hiddenMult: number;
  kind: "RELOAD" | "SPLIT" | "ABSORB" | string;
  score: number;
  status: "ACTIVE" | "FILLED" | string;
  firstTs: number;
  lastTs: number;
  durationSec: number;
}

export interface WhalePositionRow {
  coin: string;
  sym: string;
  side: "long" | "short";
  size: number;
  usd: number;
  entryPx: number;
  liqPx: number | null;
  upnlUsd: number;
  leverage: number | null;
}

export interface WhaleOrderRow {
  id: string;
  address: string;
  shortAddress: string;
  displayName: string;
  hasName: boolean;
  nameSource: "hyperliquid_leaderboard" | "wallet" | "custom" | "verified_seed" | string;
  hyperdashUrl: string;
  accountValueUsd: number;
  dayVlmUsd: number;
  allTimePnlUsd: number;
  roiAllTimePct?: number;
  marginUsedPct?: number;
  effLeverage?: number;
  winPosPct?: number | null;
  isSmartMoney?: boolean;
  tierTag?: "APEX" | "PRO" | "SMART" | "WHALE" | "DEGEN" | "TRADER" | string;
  coin: string;
  sym: string;
  side: "buy" | "sell";
  price: number;
  sz: number;
  origSz: number;
  usd: number;
  orderType: string;
  isTrigger: boolean;
  triggerPx: number | null;
  reduceOnly: boolean;
  isPositionTpsl: boolean;
  isTwoSided: boolean;
  styleTag: "DIR" | "MM" | "TPSL" | string;
  distPct: number | null;
  timestamp: number;
  posSide: "long" | "short" | null;
  posUsd: number | null;
  posEntryPx: number | null;
  posLiqPx: number | null;
  posUpnlUsd: number | null;
}

export interface WhaleWalletSummary {
  address: string;
  shortAddress: string;
  displayName: string;
  hasName: boolean;
  nameSource: string;
  hyperdashUrl: string;
  accountValueUsd: number;
  dayVlmUsd: number;
  allTimePnlUsd: number;
  roiAllTimePct?: number;
  marginUsedPct?: number;
  effLeverage?: number;
  winPosCount?: number;
  openPosCount?: number;
  winPosPct?: number | null;
  totalUpnlUsd?: number;
  isSmartMoney?: boolean;
  tierTag?: string;
  orderCount: number;
  buyOrdersUsd: number;
  sellOrdersUsd: number;
  positions: WhalePositionRow[];
}

export interface WhalesPayload {
  ok: boolean;
  sym: string;
  hlCoin: string;
  dex: "main" | "xyz" | string;
  scope: "sym" | "all";
  midPrice: number | null;
  trackedWallets: number;
  namedWallets: number;
  smartWallets?: number;
  activeWalletsWithOrders: number;
  smartMoneyOrdersCount?: number;
  count: number;
  buyOrdersUsd: number;
  sellOrdersUsd: number;
  orders: WhaleOrderRow[];
  wallets: WhaleWalletSummary[];
  leaderboardAgeSec: number;
  generatedAt: number;
}

export interface BookmapWallRow {
  id: string;
  exchange: string;
  marketType: "Perp" | "Spot" | string;
  side: "bid" | "ask";
  price: number;
  distPct: number;
  initialUsd: number;
  remainingUsd: number;
  filledUsd: number;
  usd: number;
  fillCount: number;
  startAt: number;
  updatedAt: number;
  endAt: number | null;
  ageSec: number;
  status: "Open" | "Partially filled" | "Filled" | "Cancelled" | string;
  isOpen: boolean;
}

export interface BookmapLargeTradeRow {
  id: string;
  ts: number;
  price: number;
  usd: number;
  side: "buy" | "sell";
  exchange: string;
}

export interface BookmapExchangeSummary {
  exchange: string;
  marketType: string;
  bidUsd: number;
  askUsd: number;
  netUsd: number;
  count: number;
}

export interface WhaleBookmapPayload {
  ok: boolean;
  sym: string;
  tf: string;
  window: string;
  minUsd: number;
  market: "all" | "futures" | "spot" | string;
  exchange: string;
  bandPct: number;
  supported: boolean;
  reason?: string;
  lastPrice: number;
  supportedExchanges: string[];
  imbalance: {
    bidUsd: number;
    askUsd: number;
    totalBidUsd: number;
    totalAskUsd: number;
    bidPct: number;
    askPct: number;
    bandPct: number;
  };
  nearestAsk: BookmapWallRow | null;
  nearestBid: BookmapWallRow | null;
  largestWall: BookmapWallRow | null;
  openCount: number;
  historyCount: number;
  placed1h: number;
  cancelled1h: number;
  wallStructure: string;
  byExchange: BookmapExchangeSummary[];
  openWalls: BookmapWallRow[];
  historyWalls: BookmapWallRow[];
  bookmapBands: BookmapWallRow[];
  largeTrades: BookmapLargeTradeRow[];
  generatedAt: number;
}

export interface EntityStoppingSignal {
  id: string;
  label: string;
  triggered: boolean;
  weight: number;
  detail: string;
}

export interface EntityAggTradeTier {
  key: string;
  label: string;
  buyUsd: number;
  sellUsd: number;
  netUsd: number;
  totalUsd: number;
  count: number;
  buyPct: number;
}

export interface EntityHlTraderRow {
  address: string;
  alias: string;
  hasAlias: boolean;
  tierTag: string;
  isSmartMoney: boolean;
  accountValueUsd: number;
  allTimePnlUsd: number;
  buyUsd: number;
  sellUsd: number;
  netUsd: number;
  totalUsd: number;
  takerBuyUsd: number;
  takerSellUsd: number;
  trades: number;
  role: string;
}

export interface EntityHlPositionRow {
  alias: string;
  address: string;
  tierTag: string;
  isSmartMoney: boolean;
  side: string;
  usd: number;
  upnlUsd: number;
  entryPx: number;
  liqPx: number | null;
}

export interface EntityCotCohortRow {
  name: string;
  long: number;
  short: number;
  net: number;
  weeklyNetChange: number;
  pctOiLong: number;
  pctOiShort: number;
  tradersLong: number;
  tradersShort: number;
}

export interface EntityFlowPayload {
  ok: boolean;
  sym: string;
  supported: boolean;
  reason?: string;
  binanceSymbol?: string | null;
  hlCoin?: string;
  hlDex?: string;
  pushStatus: string;
  pushDirection: string;
  stopConfidenceScore: number;
  dominantPusher: string;
  stoppingSignals: EntityStoppingSignal[];
  cohorts: {
    topPosRatio?: number | null;
    topPosRatioDelta1h?: number;
    topAccRatio?: number | null;
    topAccRatioDelta1h?: number;
    globalAccRatio?: number | null;
    globalRatioDelta1h?: number;
    takerBuySellRatio?: number | null;
    takerBuySellDelta?: number;
    oiUsd?: number | null;
    oiDelta1hPct?: number;
    oiQuadrant?: string;
    vpinPct?: number | null;
    kyleLambdaRecentBpsPerM?: number | null;
    kyleLambdaPriorBpsPerM?: number | null;
    kyleImpactRatio?: number | null;
  };
  klineMetrics: {
    lastClose?: number | null;
    pct1h?: number;
    pct4h?: number;
    kyleLambdaRecentBpsPerM?: number | null;
    kyleLambdaPriorBpsPerM?: number | null;
    kyleImpactRatio?: number | null;
    vpinPct?: number | null;
    vol1hUsd?: number;
    delta1hUsd?: number;
    deltaPrior1hUsd?: number;
    volRatioRecentVsPrior?: number | null;
  };
  aggTradesBuckets: {
    tradeCount: number;
    windowMin: number;
    totalUsd: number;
    netUsd: number;
    whaleNetUsd: number;
    whaleSharePct: number;
    priorBigNetUsd: number;
    recentBigNetUsd: number;
    tiers: EntityAggTradeTier[];
  };
  hlRecentEntities: {
    available?: boolean;
    hlCoin?: string;
    tradeCount: number;
    uniqueWallets: number;
    namedWallets: number;
    totalUsd: number;
    takerBuyUsd: number;
    takerSellUsd: number;
    takerNetUsd: number;
    buyers: EntityHlTraderRow[];
    sellers: EntityHlTraderRow[];
  };
  hlOpenPositions: EntityHlPositionRow[];
  crossVenue: {
    available: boolean;
    bnPrice?: number | null;
    futuresSymbol?: string;
    futuresPrice?: number | null;
    comexBasisBps?: number | null;
    etfSymbol?: string;
    etfPrice?: number | null;
    etf5mVol?: number | null;
    etfVolRatio?: number | null;
    paxgPrice?: number | null;
    paxgBasisBps?: number | null;
    mt5Symbol?: string;
    mt5SpotBid?: number | null;
    mt5SpotAsk?: number | null;
    mt5SpotMid?: number | null;
    mt5SpreadBps?: number | null;
    mt5BasisBps?: number | null;
  };
  cot: {
    available: boolean;
    contractCode?: string;
    contractLabel?: string;
    reportDate?: string;
    openInterest?: number;
    oiChange?: number;
    weeklyBias?: string;
    top4NetLongPct?: number;
    top4NetShortPct?: number;
    top8GrossShortPct?: number;
    cohorts?: EntityCotCohortRow[];
    reason?: string;
  };
  generatedAt: number;
}

export type LadderGranularity = "fine" | "medium" | "coarse";

export interface LadderLevelRow {
  price: number;
  minPrice: number;
  maxPrice: number;
  distPct: number;
  belowUsd: number;
  aboveUsd: number;
  cumBelowUsd: number;
  cumAboveUsd: number;
  belowCount: number;
  aboveCount: number;
  sources: string[];
}

export interface LadderBookSeries {
  levels: LadderLevelRow[];
  belowBars: number[];
  aboveBars: number[];
  cumBelow: number[];
  cumAbove: number[];
  currentIndex: number;
  maxBarValue: number;
  maxCumulativeValue: number;
  stepSize: number;
  totalBelowUsd: number;
  totalAboveUsd: number;
}

export interface StopLiqDominoPair {
  direction: "above" | "below";
  kind: "BULLISH_SQUEEZE_DOMINO" | "BEARISH_FLUSH_DOMINO" | string;
  ignitionStopPx: number;
  ignitionStopUsd: number;
  stopDistPct: number;
  liqWallPx: number;
  liqWallUsd: number;
  liqDistPct: number;
  gapPct: number;
  combinedUsd: number;
  score: number;
  sources: string[];
}

export interface LaddersPayload {
  ok: boolean;
  available: boolean;
  sym: string;
  mark: number;
  granularity: LadderGranularity;
  maxLeverage?: number;
  liquidations: LadderBookSeries;
  stops: LadderBookSeries;
  dominoes: {
    above: StopLiqDominoPair[];
    below: StopLiqDominoPair[];
    all: StopLiqDominoPair[];
  };
  hlWhaleStops?: { wallet: string; side: string; price: number; usd: number; orderType: string }[];
  hlWhaleLiqs?: { wallet: string; side: string; liqPx: number; usd: number; leverage?: number | null }[];
  coverageNote?: string;
  generatedAt: number;
  reason?: string;
}

export interface DomLevelRow {
  price: number;
  side: "buy" | "sell";
  bnUsd: number;
  okxUsd: number;
  bybUsd: number;
  gtUsd: number;
  krUsd?: number;
  hlUsd?: number;
  totalUsd: number;
  totalQty: number;
  cumUsd: number;
  pct: number;
}

export interface DomSnapshot {
  ok: boolean;
  available?: boolean;
  supported?: boolean;
  degraded?: boolean;
  reason?: string;
  sym: string;
  binStep: number;
  bestBid: number;
  bestAsk: number;
  midPrice: number;
  spreadBps: number;
  bidTotalUsd: number;
  askTotalUsd: number;
  imbalancePct: number;
  bids: DomLevelRow[];
  asks: DomLevelRow[];
  generatedAt: number;
}

export interface HighlightedLevel {
  key: string;
  price: number;
  side: string;
  label: string;
  usd: number;
  tfs: string[];
}

export interface HitLevelRecord {
  key: string;
  sym: string;
  price: number;
  side: string;
  hitTs: number;
  hitUtc: string;
  distPct: number;
  tfs: string[];
  usd: number;
  label: string;
}

export interface GexLevelItem {
  key: string;
  label: string;
  price: number;
  gexUsd: number;
  color: string;
  style: "solid" | "dashed" | "dotted" | string;
}

export interface GexStrikeBar {
  strike: number;
  callGex: number;
  putGex: number;
  netGex: number;
  callOi: number;
  putOi: number;
}

export interface GexPayload {
  ok: boolean;
  available: boolean;
  sym: string;
  reason?: string;
  sources?: string[];
  legsCounted?: number;
  spot?: number;
  regime?: "POSITIVE_GAMMA_PIN" | "NEGATIVE_GAMMA_EXPANSION" | string;
  netGexUsdPer1Pct?: number;
  gammaFlipPrice?: number | null;
  p1Price?: number | null;
  n1Price?: number | null;
  n2Price?: number | null;
  absGexPrice?: number | null;
  maxPain?: number | null;
  oneDMax?: number | null;
  oneDMin?: number | null;
  levels: GexLevelItem[];
  strikes: GexStrikeBar[];
}

export interface HitToast {
  id: string;
  title: string;
  subtitle: string;
  side: string;
  sym?: string;
  kind?: "bos_watch" | "bos_confirm" | string;
}

export interface SweepZonePrediction {
  side: "short" | "long";
  wall_price: number;
  zone_low: number;
  zone_high: number;
  zone_usd: number;
  dist_pct: number;
  edge_dist_pct: number;
  barrier_sigma: number;
  wall_norm: number;
  salience: number;
  sweep_prob: {
    "30m": number;
    "1h": number;
    "2h": number;
    "4h": number;
    "12h": number;
    "24h": number;
  };
  gbm_physics_prob: Record<string, number>;
  hazard_multiplier_vs_physics: number;
  hazard_regime: "IMMINENT_SWEEP" | "RED_ALERT_IGNITED" | "ELEVATED_HAZARD" | "NEUTRAL_DIFFUSIVE" | "DORMANT_CUSHIONED" | string;
  urgency_score: number;
  eta_countdown_sec: number;
  danger_window_sec: number;
  target_hit_ts_ms: number;
  danger_open_ts_ms: number;
  first_sweep_win_prob?: number;
  eta_hours: {
    p25: number;
    median_p50: number;
    p75: number;
    conditional_24h_median: number;
  };
  expected_post_sweep_base: {
    reversal_prior_pct: number;
    cascade_prior_pct: number;
    note: string;
  };
  top_drivers: string[];
}

export interface SweepDualRace {
  short_wall_price: number;
  long_wall_price: number;
  martingale_short_first_prob: number;
  forensic_short_first_prob: number;
  forensic_long_first_prob: number;
  favored_first_sweep: "SHORT_WALL_ABOVE" | "LONG_WALL_BELOW" | string;
}

export interface SweepTimingPayload {
  ok: boolean;
  symbol: string;
  computed_at_ms: number;
  as_of_ts: number;
  as_of_utc: string;
  spot_price: number;
  bar_sigma_15m_pct: number;
  utc_session_clock_multiplier: number;
  hottest_zone: SweepZonePrediction | null;
  short_walls_above: SweepZonePrediction[];
  long_walls_below: SweepZonePrediction[];
  dual_wall_first_passage_race: SweepDualRace | null;
}

export interface SweepRadarItem {
  sym: string;
  spot_price: number;
  computed_at_ms: number;
  utc_session_clock_multiplier: number;
  hottest_zone: SweepZonePrediction;
  short_top: SweepZonePrediction | null;
  long_top: SweepZonePrediction | null;
  dual_race: SweepDualRace | null;
}

export interface SweepRadarPayload {
  ok: boolean;
  generated_at_ms: number;
  count: number;
  items: SweepRadarItem[];
}

export type AssetClassId = "crypto" | "forex" | "commodity" | "index" | "equity";

export type SweepRadarPack =
  | "core"
  | "crypto"
  | "forex"
  | "commodities"
  | "indices"
  | "equities"
  | "all";

export interface AssetCatalogEntry {
  sym: string;
  label: string;
  assetClass: AssetClassId;
  subClass: string;
}

export interface AssetGroup {
  id: AssetClassId;
  title: string;
  badge: string;
  items: AssetCatalogEntry[];
}

export const ASSET_GROUPS: AssetGroup[] = [
  {
    id: "crypto",
    title: "Crypto Perpetuals (Majors · L1 · DeFi · AI · Meme)",
    badge: "CRYPTO",
    items: [
      { sym: "BTC", label: "Bitcoin", assetClass: "crypto", subClass: "Major" },
      { sym: "ETH", label: "Ethereum", assetClass: "crypto", subClass: "Major" },
      { sym: "SOL", label: "Solana", assetClass: "crypto", subClass: "Major" },
      { sym: "XRP", label: "XRP", assetClass: "crypto", subClass: "Major" },
      { sym: "BNB", label: "BNB", assetClass: "crypto", subClass: "Major" },
      { sym: "DOGE", label: "Dogecoin", assetClass: "crypto", subClass: "Meme" },
      { sym: "ADA", label: "Cardano", assetClass: "crypto", subClass: "L1" },
      { sym: "AVAX", label: "Avalanche", assetClass: "crypto", subClass: "L1" },
      { sym: "LINK", label: "Chainlink", assetClass: "crypto", subClass: "Oracle" },
      { sym: "LTC", label: "Litecoin", assetClass: "crypto", subClass: "Major" },
      { sym: "DOT", label: "Polkadot", assetClass: "crypto", subClass: "L1" },
      { sym: "UNI", label: "Uniswap", assetClass: "crypto", subClass: "DeFi" },
      { sym: "AAVE", label: "Aave", assetClass: "crypto", subClass: "DeFi" },
      { sym: "BCH", label: "Bitcoin Cash", assetClass: "crypto", subClass: "Major" },
      { sym: "NEAR", label: "NEAR Protocol", assetClass: "crypto", subClass: "L1/AI" },
      { sym: "XLM", label: "Stellar", assetClass: "crypto", subClass: "Major" },
      { sym: "XMR", label: "Monero", assetClass: "crypto", subClass: "Privacy" },
      { sym: "INJ", label: "Injective", assetClass: "crypto", subClass: "DeFi" },
      { sym: "SUI", label: "Sui", assetClass: "crypto", subClass: "L1" },
      { sym: "HYPE", label: "Hyperliquid", assetClass: "crypto", subClass: "Perp DEX" },
      { sym: "1000PEPE", label: "Pepe (1000x)", assetClass: "crypto", subClass: "Meme" },
      { sym: "1000SHIB", label: "Shiba Inu (1000x)", assetClass: "crypto", subClass: "Meme" },
      { sym: "1000BONK", label: "Bonk (1000x)", assetClass: "crypto", subClass: "Meme" },
      { sym: "WIF", label: "dogwifhat", assetClass: "crypto", subClass: "Meme" },
      { sym: "ZEC", label: "Zcash", assetClass: "crypto", subClass: "Privacy" },
      { sym: "TAO", label: "Bittensor", assetClass: "crypto", subClass: "AI" },
      { sym: "TRX", label: "TRON", assetClass: "crypto", subClass: "L1" },
      { sym: "APT", label: "Aptos", assetClass: "crypto", subClass: "L1" },
      { sym: "ARB", label: "Arbitrum", assetClass: "crypto", subClass: "L2" },
      { sym: "OP", label: "Optimism", assetClass: "crypto", subClass: "L2" },
      { sym: "TIA", label: "Celestia", assetClass: "crypto", subClass: "Modular" },
      { sym: "SEI", label: "Sei", assetClass: "crypto", subClass: "L1" },
      { sym: "HBAR", label: "Hedera", assetClass: "crypto", subClass: "L1" },
      { sym: "WLD", label: "Worldcoin", assetClass: "crypto", subClass: "AI" },
      { sym: "ENA", label: "Ethena", assetClass: "crypto", subClass: "DeFi" },
      { sym: "PENDLE", label: "Pendle", assetClass: "crypto", subClass: "DeFi" },
      { sym: "RENDER", label: "Render", assetClass: "crypto", subClass: "AI" },
      { sym: "ONDO", label: "Ondo Finance", assetClass: "crypto", subClass: "RWA" },
      { sym: "TRUMP", label: "Official Trump", assetClass: "crypto", subClass: "Meme" },
      { sym: "FARTCOIN", label: "Fartcoin", assetClass: "crypto", subClass: "Meme" },
      { sym: "PAXG", label: "PAX Gold", assetClass: "crypto", subClass: "Gold Token" },
      { sym: "ATOM", label: "Cosmos", assetClass: "crypto", subClass: "L1" },
      { sym: "DASH", label: "Dash", assetClass: "crypto", subClass: "Payments" },
      { sym: "FIL", label: "Filecoin", assetClass: "crypto", subClass: "Storage" },
      { sym: "GRT", label: "The Graph", assetClass: "crypto", subClass: "Indexing" },
      { sym: "NEO", label: "Neo", assetClass: "crypto", subClass: "L1" },
      { sym: "VET", label: "VeChain", assetClass: "crypto", subClass: "L1" },
      { sym: "YFI", label: "yearn.finance", assetClass: "crypto", subClass: "DeFi" },
      { sym: "ZRX", label: "0x Protocol", assetClass: "crypto", subClass: "DeFi" },
    ],
  },
  {
    id: "forex",
    title: "Forex G8 Spot & Crosses (MT5 · CME · HL · Kraken · BIS)",
    badge: "FOREX",
    items: [
      { sym: "EURUSD", label: "Euro / US Dollar", assetClass: "forex", subClass: "G10 Major" },
      { sym: "GBPUSD", label: "British Pound / US Dollar", assetClass: "forex", subClass: "G10 Major" },
      { sym: "USDJPY", label: "US Dollar / Japanese Yen", assetClass: "forex", subClass: "G10 Major" },
      { sym: "AUDUSD", label: "Australian Dollar / USD", assetClass: "forex", subClass: "Commodity FX" },
      { sym: "USDCAD", label: "US Dollar / Canadian Dollar", assetClass: "forex", subClass: "Commodity FX" },
      { sym: "USDCHF", label: "US Dollar / Swiss Franc", assetClass: "forex", subClass: "Safe Haven" },
      { sym: "NZDUSD", label: "New Zealand Dollar / USD", assetClass: "forex", subClass: "Commodity FX" },
      { sym: "EURGBP", label: "Euro / British Pound", assetClass: "forex", subClass: "G10 Cross" },
      { sym: "EURJPY", label: "Euro / Japanese Yen", assetClass: "forex", subClass: "G10 Cross" },
      { sym: "GBPJPY", label: "British Pound / Japanese Yen", assetClass: "forex", subClass: "G10 Cross" },
      { sym: "AUDJPY", label: "Australian Dollar / Yen", assetClass: "forex", subClass: "Risk Cross" },
      { sym: "EURCHF", label: "Euro / Swiss Franc", assetClass: "forex", subClass: "G10 Cross" },
      { sym: "CADJPY", label: "Canadian Dollar / Yen", assetClass: "forex", subClass: "G10 Cross" },
      { sym: "NZDJPY", label: "New Zealand Dollar / Yen", assetClass: "forex", subClass: "G10 Cross" },
      { sym: "EURAUD", label: "Euro / Australian Dollar", assetClass: "forex", subClass: "G10 Cross" },
      { sym: "GBPCAD", label: "British Pound / Canadian Dollar", assetClass: "forex", subClass: "G10 Cross" },
      { sym: "GBPAUD", label: "British Pound / Australian Dollar", assetClass: "forex", subClass: "G10 Cross" },
      { sym: "CHFJPY", label: "Swiss Franc / Japanese Yen", assetClass: "forex", subClass: "G10 Cross" },
      { sym: "EURCAD", label: "Euro / Canadian Dollar", assetClass: "forex", subClass: "G10 Cross" },
      { sym: "GBPNZD", label: "British Pound / NZ Dollar", assetClass: "forex", subClass: "G10 Cross" },
      { sym: "GBPCHF", label: "British Pound / Swiss Franc", assetClass: "forex", subClass: "G10 Cross" },
      { sym: "EURNZD", label: "Euro / NZ Dollar", assetClass: "forex", subClass: "G10 Cross" },
      { sym: "AUDCAD", label: "Australian Dollar / Canadian Dollar", assetClass: "forex", subClass: "G10 Cross" },
      { sym: "NZDCAD", label: "New Zealand Dollar / Canadian Dollar", assetClass: "forex", subClass: "G10 Cross" },
      { sym: "AUDNZD", label: "Australian Dollar / NZ Dollar", assetClass: "forex", subClass: "G10 Cross" },
      { sym: "CADCHF", label: "Canadian Dollar / Swiss Franc", assetClass: "forex", subClass: "G10 Cross" },
      { sym: "AUDCHF", label: "Australian Dollar / Swiss Franc", assetClass: "forex", subClass: "G10 Cross" },
      { sym: "NZDCHF", label: "New Zealand Dollar / Swiss Franc", assetClass: "forex", subClass: "G10 Cross" },
      { sym: "USDCNH", label: "US Dollar / Offshore Yuan", assetClass: "forex", subClass: "EM Major" },
      { sym: "USDDKK", label: "US Dollar / Danish Krone", assetClass: "forex", subClass: "Nordic Cross" },
      { sym: "EURHKD", label: "Euro / Hong Kong Dollar", assetClass: "forex", subClass: "APAC Cross" },
      { sym: "USDSGD", label: "US Dollar / Singapore Dollar", assetClass: "forex", subClass: "APAC Cross" },
      { sym: "EURSGD", label: "Euro / Singapore Dollar", assetClass: "forex", subClass: "APAC Cross" },
      { sym: "SGDJPY", label: "Singapore Dollar / Japanese Yen", assetClass: "forex", subClass: "APAC Cross" },
      { sym: "GBPSGD", label: "British Pound / Singapore Dollar", assetClass: "forex", subClass: "APAC Cross" },
      { sym: "AUDSGD", label: "Australian Dollar / Singapore Dollar", assetClass: "forex", subClass: "APAC Cross" },
      { sym: "NZDSGD", label: "NZ Dollar / Singapore Dollar", assetClass: "forex", subClass: "APAC Cross" },
      { sym: "USDMXN", label: "US Dollar / Mexican Peso", assetClass: "forex", subClass: "EM Cross" },
      { sym: "USDZAR", label: "US Dollar / South African Rand", assetClass: "forex", subClass: "EM Cross" },
      { sym: "USDSEK", label: "US Dollar / Swedish Krona", assetClass: "forex", subClass: "Nordic Cross" },
      { sym: "EURNOK", label: "Euro / Norwegian Krone", assetClass: "forex", subClass: "Nordic Cross" },
      { sym: "USDNOK", label: "US Dollar / Norwegian Krone", assetClass: "forex", subClass: "Nordic Cross" },
      { sym: "USDHUF", label: "US Dollar / Hungarian Forint", assetClass: "forex", subClass: "EM Cross" },
    ],
  },
  {
    id: "commodity",
    title: "Metals & Energy (TradFi Perps)",
    badge: "COMMODITY",
    items: [
      { sym: "XAU", label: "Gold", assetClass: "commodity", subClass: "Precious Metal" },
      { sym: "XAG", label: "Silver", assetClass: "commodity", subClass: "Precious Metal" },
      { sym: "XPT", label: "Platinum", assetClass: "commodity", subClass: "Precious Metal" },
      { sym: "XPD", label: "Palladium", assetClass: "commodity", subClass: "Precious Metal" },
      { sym: "CL", label: "WTI Crude Oil", assetClass: "commodity", subClass: "Energy" },
      { sym: "BZ", label: "Brent Crude Oil", assetClass: "commodity", subClass: "Energy" },
      { sym: "NATGAS", label: "Natural Gas", assetClass: "commodity", subClass: "Energy" },
      { sym: "COPPER", label: "Copper", assetClass: "commodity", subClass: "Industrial Metal" },
      { sym: "GAUUSD", label: "Gold 1g CFD (GAUUSD)", assetClass: "commodity", subClass: "Precious Metal" },
      { sym: "UKBRENT", label: "Brent Crude CFD", assetClass: "commodity", subClass: "Energy" },
    ],
  },
  {
    id: "index",
    title: "Index & Thematic ETFs (TradFi Perps)",
    badge: "ETF",
    items: [
      { sym: "SPY", label: "S&P 500 ETF", assetClass: "index", subClass: "US Broad Index" },
      { sym: "QQQ", label: "Nasdaq 100 ETF", assetClass: "index", subClass: "US Tech Index" },
      { sym: "IWM", label: "Russell 2000 ETF", assetClass: "index", subClass: "US Small Cap" },
      { sym: "SOXL", label: "3x Semis Bull", assetClass: "index", subClass: "Leveraged Semis" },
      { sym: "SOXS", label: "3x Semis Bear", assetClass: "index", subClass: "Inverse Semis" },
      { sym: "TQQQ", label: "3x Nasdaq Bull", assetClass: "index", subClass: "Leveraged Tech" },
      { sym: "SMH", label: "Semiconductor ETF", assetClass: "index", subClass: "Semis" },
      { sym: "XLE", label: "Energy Select ETF", assetClass: "index", subClass: "Energy" },
      { sym: "GDX", label: "Gold Miners ETF", assetClass: "index", subClass: "Miners" },
      { sym: "IBIT", label: "iShares Bitcoin ETF", assetClass: "index", subClass: "Spot BTC ETF" },
      { sym: "EWY", label: "MSCI South Korea ETF", assetClass: "index", subClass: "Asia Index" },
      { sym: "EWJ", label: "MSCI Japan ETF", assetClass: "index", subClass: "Asia Index" },
      { sym: "KORU", label: "3x South Korea Bull", assetClass: "index", subClass: "Leveraged Asia" },
      { sym: "SP500", label: "S&P 500 Cash CFD", assetClass: "index", subClass: "US Broad Index" },
      { sym: "NDX100", label: "Nasdaq 100 Cash CFD", assetClass: "index", subClass: "US Tech Index" },
      { sym: "US30", label: "Dow Jones 30 Cash CFD", assetClass: "index", subClass: "US Blue Chip" },
      { sym: "GER30", label: "Germany 40 / DAX Cash CFD", assetClass: "index", subClass: "Europe Index" },
      { sym: "JP225", label: "Nikkei 225 CFD", assetClass: "index", subClass: "Asia Index" },
      { sym: "HK50", label: "Hang Seng 50 CFD", assetClass: "index", subClass: "Asia Index" },
      { sym: "US2000", label: "Russell 2000 CFD", assetClass: "index", subClass: "US Small Cap" },
      { sym: "UK100", label: "FTSE 100 CFD", assetClass: "index", subClass: "Europe Index" },
      { sym: "AU200", label: "ASX 200 CFD", assetClass: "index", subClass: "APAC Index" },
      { sym: "FR40", label: "CAC 40 CFD", assetClass: "index", subClass: "Europe Index" },
      { sym: "STOXX50", label: "Euro Stoxx 50 CFD", assetClass: "index", subClass: "Europe Index" },
      { sym: "SWISS20", label: "SMI 20 CFD", assetClass: "index", subClass: "Europe Index" },
      { sym: "NETH25", label: "AEX 25 CFD", assetClass: "index", subClass: "Europe Index" },
      { sym: "CHINA50", label: "China A50 CFD", assetClass: "index", subClass: "Asia Index" },
    ],
  },
  {
    id: "equity",
    title: "Equities, Crypto Proxies & Pre-IPO (TradFi Perps)",
    badge: "EQUITY",
    items: [
      { sym: "NVDA", label: "NVIDIA", assetClass: "equity", subClass: "Mag7 / AI" },
      { sym: "AAPL", label: "Apple", assetClass: "equity", subClass: "Mag7" },
      { sym: "MSFT", label: "Microsoft", assetClass: "equity", subClass: "Mag7" },
      { sym: "GOOGL", label: "Alphabet", assetClass: "equity", subClass: "Mag7" },
      { sym: "AMZN", label: "Amazon", assetClass: "equity", subClass: "Mag7" },
      { sym: "META", label: "Meta Platforms", assetClass: "equity", subClass: "Mag7" },
      { sym: "TSLA", label: "Tesla", assetClass: "equity", subClass: "Mag7 / EV" },
      { sym: "AMD", label: "AMD", assetClass: "equity", subClass: "Semis" },
      { sym: "AVGO", label: "Broadcom", assetClass: "equity", subClass: "Semis" },
      { sym: "TSM", label: "TSMC", assetClass: "equity", subClass: "Semis" },
      { sym: "INTC", label: "Intel", assetClass: "equity", subClass: "Semis" },
      { sym: "MU", label: "Micron", assetClass: "equity", subClass: "Memory" },
      { sym: "SNDK", label: "SanDisk", assetClass: "equity", subClass: "Memory" },
      { sym: "ARM", label: "Arm Holdings", assetClass: "equity", subClass: "Semis" },
      { sym: "ASML", label: "ASML", assetClass: "equity", subClass: "Semis" },
      { sym: "ORCL", label: "Oracle", assetClass: "equity", subClass: "Cloud / AI" },
      { sym: "PLTR", label: "Palantir", assetClass: "equity", subClass: "AI / Defense" },
      { sym: "NFLX", label: "Netflix", assetClass: "equity", subClass: "Media" },
      { sym: "CRWD", label: "CrowdStrike", assetClass: "equity", subClass: "Cybersecurity" },
      { sym: "SMCI", label: "Super Micro", assetClass: "equity", subClass: "AI Servers" },
      { sym: "DELL", label: "Dell Technologies", assetClass: "equity", subClass: "AI Infra" },
      { sym: "MSTR", label: "Strategy (MicroStrategy)", assetClass: "equity", subClass: "Crypto Proxy" },
      { sym: "COIN", label: "Coinbase", assetClass: "equity", subClass: "Crypto Proxy" },
      { sym: "HOOD", label: "Robinhood", assetClass: "equity", subClass: "Broker / Crypto" },
      { sym: "CRCL", label: "Circle", assetClass: "equity", subClass: "Crypto Proxy" },
      { sym: "JPM", label: "JPMorgan Chase", assetClass: "equity", subClass: "Financials" },
      { sym: "GS", label: "Goldman Sachs", assetClass: "equity", subClass: "Financials" },
      { sym: "XOM", label: "Exxon Mobil", assetClass: "equity", subClass: "Energy" },
      { sym: "LLY", label: "Eli Lilly", assetClass: "equity", subClass: "Healthcare" },
      { sym: "BABA", label: "Alibaba", assetClass: "equity", subClass: "China Tech" },
      { sym: "CRWV", label: "CoreWeave", assetClass: "equity", subClass: "AI Compute" },
      { sym: "NBIS", label: "Nebius Group", assetClass: "equity", subClass: "AI Compute" },
      { sym: "MC", label: "LVMH Moet Hennessy", assetClass: "equity", subClass: "EU Luxury" },
      { sym: "MBG", label: "Mercedes-Benz Group", assetClass: "equity", subClass: "EU Auto" },
      { sym: "ADS", label: "Adidas AG", assetClass: "equity", subClass: "EU Apparel" },
      { sym: "BAYN", label: "Bayer AG", assetClass: "equity", subClass: "EU Pharma" },
      { sym: "BMW", label: "BMW AG", assetClass: "equity", subClass: "EU Auto" },
      { sym: "VOW3", label: "Volkswagen AG", assetClass: "equity", subClass: "EU Auto" },
      { sym: "NKE", label: "Nike Inc.", assetClass: "equity", subClass: "US Apparel" },
      { sym: "KO", label: "Coca-Cola Co.", assetClass: "equity", subClass: "US Staples" },
      { sym: "SPCX", label: "SpaceX Pre-IPO", assetClass: "equity", subClass: "Pre-IPO" },
      { sym: "OPENAI", label: "OpenAI Pre-IPO", assetClass: "equity", subClass: "Pre-IPO" },
      { sym: "ANT", label: "Anthropic Pre-IPO", assetClass: "equity", subClass: "Pre-IPO" },
    ],
  },
];

export const ASSET_META: Record<string, AssetCatalogEntry> = Object.fromEntries(
  ASSET_GROUPS.flatMap((g) => g.items.map((item) => [item.sym, item])),
);

export const RADAR_PACK_OPTIONS: Array<{ id: SweepRadarPack; label: string; syms: string[] }> = [
  { id: "core", label: "Core Cross-Asset", syms: ["BTC", "ETH", "SOL", "XAU", "XAG", "CL", "EURUSD", "USDJPY", "SPY", "QQQ", "NVDA", "TSLA"] },
  { id: "crypto", label: "Crypto Hot", syms: ["BTC", "ETH", "SOL", "XRP", "BNB", "DOGE", "SUI", "HYPE", "1000PEPE", "ZEC", "TAO", "AVAX"] },
  { id: "forex", label: "Forex G8", syms: ["EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "USDCHF", "NZDUSD", "EURGBP", "EURJPY", "GBPJPY"] },
  { id: "commodities", label: "Metals & Oil", syms: ["XAU", "XAG", "XPT", "XPD", "CL", "BZ", "NATGAS", "COPPER", "PAXG"] },
  { id: "indices", label: "Indices & ETFs", syms: ["SPY", "QQQ", "IWM", "SOXL", "SOXS", "TQQQ", "SMH", "XLE", "GDX", "IBIT", "EWY", "EWJ"] },
  { id: "equities", label: "Top Stocks", syms: ["NVDA", "AAPL", "MSFT", "GOOGL", "AMZN", "META", "TSLA", "AMD", "AVGO", "TSM", "PLTR", "MSTR", "COIN", "HOOD"] },
  { id: "all", label: "All Leaders (20)", syms: ["BTC", "ETH", "SOL", "XRP", "HYPE", "1000PEPE", "XAU", "XAG", "CL", "BZ", "EURUSD", "USDJPY", "GBPUSD", "SPY", "QQQ", "SOXL", "NVDA", "TSLA", "MSTR", "COIN"] },
];

export const SYMBOLS = ASSET_GROUPS.flatMap((g) => g.items.map((item) => item.sym));

const _FX_PAIR_RE = /^((EUR|GBP|JPY|AUD|CAD|CHF|NZD|USD){2}|USDCNH|USDDKK|EURHKD|USDSGD|EURSGD|SGDJPY|GBPSGD|AUDSGD|NZDSGD|USDMXN|USDZAR|USDSEK|EURNOK|USDNOK|USDHUF)$/;
const _FX_ALIASES: Record<string, string> = {
  EUR: "EURUSD", GBP: "GBPUSD", JPY: "USDJPY", AUD: "AUDUSD", CAD: "USDCAD", CHF: "USDCHF", NZD: "NZDUSD",
};

export function normalizeSym(sym: string): string {
  const clean = String(sym || "").trim().toUpperCase().replace(/\.[A-Z]+$/, "").replace(/USDT$/, "");
  if (!clean) return "";
  return _FX_ALIASES[clean] || clean;
}

export function isFxSym(sym: string): boolean {
  const clean = normalizeSym(sym);
  if (!clean) return false;
  if (Object.hasOwn(ASSET_META, clean) && ASSET_META[clean]?.assetClass === "forex") return true;
  return _FX_PAIR_RE.test(clean) && clean.slice(0, 3) !== clean.slice(3, 6);
}

export const ALL_Z2_SYMS: string[] = Array.from(new Set(SYMBOLS));
export const Z2_ELIGIBLE_CRYPTO_SYMS: string[] = ALL_Z2_SYMS;

export const ASSET_CLASS_BY_SYM: Record<string, AssetClassId> = Object.fromEntries(
  Object.entries(ASSET_META).map(([k, v]) => [k, v.assetClass]),
);

export function isZ2EligibleCryptoSym(sym: string): boolean {
  return Boolean(normalizeSym(sym));
}

export const SIG_COLORS: Record<string, { badge: string; marker: string; label: string }> = {
  fin:  { badge: "bg-violet-500/20 text-violet-300 ring-1 ring-violet-400/45", marker: "#a855f7", label: "FIN 0x" },
  trap: { badge: "bg-amber-500/20 text-amber-300 ring-1 ring-amber-400/45",    marker: "#fbbf24", label: "TRAP" },
  abs:  { badge: "bg-emerald-500/20 text-emerald-300 ring-1 ring-emerald-400/45", marker: "#00e5a8", label: "ABS" },
  exh:  { badge: "bg-cyan-500/20 text-cyan-300 ring-1 ring-cyan-400/45",       marker: "#22d3ee", label: "EXH" },
  div:  { badge: "bg-blue-500/20 text-blue-300 ring-1 ring-blue-400/45",       marker: "#60a5fa", label: "DIV" },
  sdiv: { badge: "bg-fuchsia-500/20 text-fuchsia-300 ring-1 ring-fuchsia-400/45", marker: "#e879f9", label: "SDIV" },
};

export interface StrategyCriteriaCheck {
  label: string;
  passed: boolean;
  actual: string;
  threshold: string;
}

export interface StrategySleeveSignal {
  id: string;
  strategyId: string;
  shortCode: string;
  strategyName: string;
  family: string;
  sym: string;
  tf: "4h" | "1d" | string;
  side: "buy" | "sell";
  grade: "A+" | "A";
  score: number;
  oosPf: number;
  oosWr: number;
  barTs: number;
  confirmTs: number;
  confirmUtc: string;
  barsAgo: number;
  entryPrice: number;
  sl: number;
  tp1: number;
  tp2r: number;
  trailAtr: number;
  exitRule: string;
  criteriaSummary: string;
  criteriaChecks: StrategyCriteriaCheck[];
}

export interface StrategyBasketLeg {
  sym: string;
  weightPct: number;
  score: number;
  price: number;
  driver: string;
}

export interface StrategyCrossSectionalBasket {
  strategyId: string;
  shortCode: string;
  name: string;
  tf: string;
  cadence: string;
  oosPf: number;
  netExposurePct: number;
  grossExposurePct: number;
  asOfTs: number;
  asOfUtc: string;
  longLegs: StrategyBasketLeg[];
  shortLegs: StrategyBasketLeg[];
}

export interface StrategySymbolMatrixRow {
  strategyId: string;
  shortCode: string;
  strategyName: string;
  tf: string;
  oosPf: number;
  oosWr: number;
  status: "SIGNAL_ACTIVE" | "ARMED" | "GATED" | "BASKET_LONG" | "BASKET_SHORT" | "NEUTRAL_RANK" | string;
  side: "buy" | "sell" | "neutral";
  passedGates: number;
  totalGates: number;
  exitRule: string;
  criteriaChecks: StrategyCriteriaCheck[];
}

export interface StrategySleevesPayload {
  ok: boolean;
  sym: string;
  universeCount: number;
  sleeveCount: number;
  portfolioMeta: {
    name: string;
    oosPf: number;
    oosCagrPct: number;
    full6yCagrPct: number;
    full6yMaxDdPct: number;
    full6ySharpe: number;
    mcProbLossPct: number;
  };
  symbolTelemetry?: {
    sym: string;
    available: boolean;
    lastClosed4hTs?: number;
    close?: number;
    breadth4h?: number;
    fundingMaBp?: number;
    smartLsZ?: number;
    vwap48Z?: number;
    cvdZ?: number;
    vpinRank?: number;
  };
  symbolCriteriaMatrix: StrategySymbolMatrixRow[];
  confirmedSignals: StrategySleeveSignal[];
  armedWatches: Array<{
    strategyId: string;
    shortCode: string;
    strategyName: string;
    sym: string;
    tf: string;
    side: "buy" | "sell";
    passedGates: number;
    totalGates: number;
    oosPf: number;
    price: number;
    barTs: number;
    criteriaSummary: string;
    missingGate: string;
  }>;
  crossSectionalBaskets: StrategyCrossSectionalBasket[];
  computedAtMs: number;
}

