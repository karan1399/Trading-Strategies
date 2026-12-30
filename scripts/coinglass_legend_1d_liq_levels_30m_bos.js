// CoinGlass Legend Custom Indicator: 1D Naked Liq Levels + 30M BOS (v3)
// Exact implementation of the Yellow-Low / Cyan-High close-through regime-shift model:
//   - YELLOW (Short-Liq Spike, green S arrow): marks NAKED Bull Floor = 1D candle LOW.
//     Trend stays BULL while no 1D candle closes below it. First 1D CLOSE < Yellow Low = SHIFT- (BEAR).
//   - CYAN (Long-Liq Spike, red L arrow): marks NAKED Bear Ceiling = 1D candle HIGH.
//     Trend stays BEAR while no 1D candle closes above it. First 1D CLOSE > Cyan High = SHIFT+ (BULL).
//   - MIXED / RANGE: price sits between an unbroken Yellow Low and an unbroken Cyan High.
//     Allows 30m Liquidation Sweep + BOS setups on BOTH sides (e.g., 10-05 & 10-11..14).
//   - NAKED ONLY: once a 1D candle closes through a level, that level retires immediately (zero clutter).
//     Optional: keeps the 1 most recently broken level faintly as a flipped S/R reference.
//
// Works on BOTH 1D (marks naked floors/ceilings & regime shifts) and 30m/15m/5m/1h/4h (adds 30m Liq + BOS).
//
// Verified backtest (BF32 Binance-only cache, 511d, 8bp RT/flip, m=722 trials):
//   - YC_PURE_BRK Z>1.5: +26.2% FULL, Sh=+0.66, DD=-23.6%, IS=+4.8%, OOS=+20.4%, 13.9 flips/yr
//     (vs EMA39D +41.7%, Sh=+0.73, DD=-34.7%, 42.1 flips/yr; vs non-liq CTRL -43.7% Sh=-0.63!)
//   - 200-draw random-day placebo: mean -1.9%, Sh=+0.04, p(Sh>=real)=0.075 [WATCH / BORDERLINE]
//   - POISON_CHECK pre 2026-05-21 = True. Keep :3058 in DRY ONLY.

export default indicator({
  title: '1D Naked Liq Levels + 30M BOS',
  overlay: true,
  channels: ['liquidation.aggregated'],
  inputs: {
    dailyMode: input.int(0, { title: '1D Liq Mode (0=Dominant Z, 1=Any Z, 2=Outlier-Robust Rank%)', min: 0, max: 2 }),
    dailyWin: input.int(30, { title: '1D Lookback Days', min: 10, max: 120 }),
    dailyMinWarmup: input.int(10, { title: '1D Min Warmup Days', min: 5, max: 30 }),
    minDailyZ: input.float(1.25, { title: 'Mode 0/1: Min 1D Liq Z (Yellow/Cyan)', min: 0.5, max: 4.0 }),
    minRankPct: input.float(75.0, { title: 'Mode 2: Min 1D Rank (%)', min: 55.0, max: 98.0 }),
    showSecondNaked: input.bool(true, { title: 'Show 2nd Active Naked Level' }),
    showLastBroken: input.bool(true, { title: 'Show Last Broken Level (Flipped S/R)' }),
    showRegimeBg: input.bool(true, { title: 'Show Subtle Regime Strip (Bull/Bear/Mixed)' }),
    showShiftMarks: input.bool(true, { title: 'Show 1D Regime Shift Markers (SHIFT+/SHIFT-)' }),
    showDailyDots: input.bool(true, { title: 'Mark Yellow/Cyan 1D Candles' }),
    maxIntradayDistPct: input.float(25.0, { title: 'Intraday Hide Far Levels (%)', min: 5.0, max: 100.0 }),
    // Intraday 30m reaction + BOS settings
    enableIntraBos: input.bool(true, { title: 'Enable 30m Liq + BOS Signals (<1D)' }),
    allowMixedBothSides: input.bool(true, { title: 'Allow Both L/S BOS in MIXED Regime' }),
    onlyWithRegime: input.bool(false, { title: 'Strict: Only L in BULL, S in BEAR' }),
    sweepTolPct: input.float(0.60, { title: 'Level Touch/Sweep Tol (%)', min: 0.05, max: 3.0 }),
    zWinDays: input.int(6, { title: 'Intraday Liq Z Window (days)', min: 2, max: 20 }),
    minIntraZ: input.float(1.50, { title: 'Min Intraday Liq Z (Sweep)', min: 0.5, max: 5.0 }),
    ttlBars: input.int(12, { title: 'BOS Watch Expiry Bars', min: 2, max: 48 }),
    tpR: input.float(2.5, { title: 'Active Trade TP (R)', min: 1.0, max: 8.0 }),
    slPadAtr: input.float(0.25, { title: 'SL Pad (x ATR14)', min: 0.0, max: 2.0 }),
    maxHoldBars: input.int(48, { title: 'Max Trade Display Bars', min: 6, max: 240 }),
    showZones: input.bool(true, { title: 'Show Active Risk/Reward Zone' }),
    highlightSpikes: input.bool(true, { title: 'Highlight Intraday Sweep Candles' }),
  },
  requests: () => ({ liq: request.coinglass('liquidation.aggregated') }),
  compute({ bar, data, inputs, info, n }) {
    // 1. Detect bar timeframe
    let barSec = 1800
    if (n >= 3) {
      const dts = []
      const samp = Math.min(n - 1, 80)
      for (let i = 1; i <= samp; i++) {
        const d = Math.floor((bar.time[i] - bar.time[i - 1]) / 1000)
        if (d > 0 && d <= 86400 * 7) dts.push(d)
      }
      if (dts.length > 0) {
        dts.sort((a, b) => a - b)
        barSec = dts[dts.length >> 1]
      }
    }
    const isDaily = barSec >= 86400
    const barsPerDay = isDaily ? 1 : Math.max(1, Math.round(86400 / barSec))
    const minBarsForFullDay = isDaily ? 1 : Math.max(1, Math.floor(barsPerDay * 0.75))

    const sRaw = (data && data.liq && data.liq.short) ? data.liq.short : []
    const lRaw = (data && data.liq && data.liq.long) ? data.liq.long : []

    // 2. Wilder ATR(14)
    const atr = new Float64Array(n)
    let trSum = 0
    for (let i = 0; i < n; i++) {
      const hi = bar.high[i]
      const lo = bar.low[i]
      const pc = i > 0 ? bar.close[i - 1] : bar.close[i]
      const curTr = Math.max(hi - lo, Math.abs(hi - pc), Math.abs(lo - pc))
      const tr = Number.isFinite(curTr) ? curTr : 0
      if (i < 14) {
        trSum += tr
        atr[i] = i === 13 ? trSum / 14 : tr
      } else {
        atr[i] = (atr[i - 1] * 13 + tr) / 14
      }
    }

    // 3. Causal intraday rolling Z (for <1D sweep detection)
    const calcRollingZ = (arr, winBars, minWarm, minSd) => {
      const out = new Float64Array(n)
      out.fill(NaN)
      const buf = new Float64Array(winBars)
      let s1 = 0, s2 = 0, head = 0, filled = 0
      for (let i = 0; i < n; i++) {
        const v = Number(arr[i] || 0)
        const y = Math.log1p(Number.isFinite(v) && v > 0 ? v : 0)
        if (filled >= minWarm) {
          const mu = s1 / filled
          const vr = s2 / filled - mu * mu
          out[i] = (y - mu) / Math.max(minSd, Math.sqrt(vr > 0 ? vr : 0))
        }
        if (filled === winBars) {
          const old = buf[head]
          s1 -= old; s2 -= old * old
        } else {
          filled++
        }
        buf[head] = y; s1 += y; s2 += y * y
        head++; if (head === winBars) head = 0
      }
      return out
    }

    const intraWin = Math.min(Math.max(48, inputs.zWinDays * barsPerDay), 1000)
    const intraMinWarm = Math.min(Math.max(24, barsPerDay), intraWin)
    const lZIntra = isDaily ? new Float64Array(n) : calcRollingZ(lRaw, intraWin, intraMinWarm, 0.25)
    const sZIntra = isDaily ? new Float64Array(n) : calcRollingZ(sRaw, intraWin, intraMinWarm, 0.25)

    // Helper: causal daily Z & percentile rank (strictly prior completed days)
    const calcZ = (hist, val, win, minW) => {
      const len = hist.length
      if (len < minW) return NaN
      const st = Math.max(0, len - win)
      const cnt = len - st
      let s1 = 0, s2 = 0
      for (let k = st; k < len; k++) { s1 += hist[k]; s2 += hist[k] * hist[k] }
      const mu = s1 / cnt
      const vr = s2 / cnt - mu * mu
      return (val - mu) / Math.max(0.15, Math.sqrt(vr > 0 ? vr : 0))
    }
    const calcRank = (hist, val, win, minW) => {
      const len = hist.length
      if (len < minW) return NaN
      const st = Math.max(0, len - win)
      let le = 0
      for (let k = st; k < len; k++) if (hist[k] <= val) le++
      return (le / (len - st)) * 100.0
    }
    const fmtDay = (sec) => {
      const d = new Date(sec * 1000)
      return String(d.getUTCMonth() + 1).padStart(2, '0') + '-' + String(d.getUTCDate()).padStart(2, '0')
    }

    // 4. Output series
    const yLo1Ser = series.make(n) // Nearest active naked Yellow Low (Bull floor)
    const yLo2Ser = series.make(n) // 2nd active naked Yellow Low
    const cHi1Ser = series.make(n) // Nearest active naked Cyan High (Bear ceiling)
    const cHi2Ser = series.make(n) // 2nd active naked Cyan High
    const lastBrkSer = series.make(n) // Most recently broken level (flipped S/R)

    const entSer = series.make(n)
    const slSer = series.make(n)
    const tpSer = series.make(n)
    const trigSer = series.make(n)

    const yCandleSig = series.make(n, 0)
    const cCandleSig = series.make(n, 0)
    const shiftBullSig = series.make(n, 0)
    const shiftBearSig = series.make(n, 0)
    const watchLSig = series.make(n, 0)
    const watchSSig = series.make(n, 0)
    const bosLSig = series.make(n, 0)
    const bosSSig = series.make(n, 0)

    const regArr = new Int8Array(n) // +1 BULL, -1 BEAR, 0 MIXED, -2 warmup
    regArr.fill(-2)
    const barMark = new Int8Array(n) // 1=longSweep, 2=shortSweep

    // 5. Naked level lists (ascending sorted floors? keep newest-filtered list, max 12 kept)
    let nakedYellow = [] // [{lvl, day}] - unbroken lows (remove on dCl < lvl)
    let nakedCyan = []   // [{lvl, day}] - unbroken highs (remove on dCl > lvl)
    let lastBroken = NaN
    let regime = -2      // -2 init, +1 BULL, -1 BEAR, 0 MIXED
    let prevShiftReg = 0 // +1 or -1 last directional break

    const dLlqHist = []
    const dSlqHist = []
    let daysDone = 0, yCount = 0, cCount = 0, shiftUpCnt = 0, shiftDnCnt = 0

    // Process one completed UTC daily bar strictly causally
    const processCompletedDay = (daySec, dOp, dHi, dLo, dCl, dLlq, dSlq, barIdx) => {
      daysDone++
      const yL = Math.log1p(dLlq)
      const yS = Math.log1p(dSlq)
      const zL = calcZ(dLlqHist, yL, inputs.dailyWin, inputs.dailyMinWarmup)
      const zS = calcZ(dSlqHist, yS, inputs.dailyWin, inputs.dailyMinWarmup)
      const rkL = calcRank(dLlqHist, yL, inputs.dailyWin, inputs.dailyMinWarmup)
      const rkS = calcRank(dSlqHist, yS, inputs.dailyWin, inputs.dailyMinWarmup)
      dLlqHist.push(yL)
      dSlqHist.push(yS)

      // 1) Check close-through breaks on EXISTING naked levels (retire broken ones!)
      let brokeYellow = false
      let brokeCyan = false
      const keepY = []
      for (let k = 0; k < nakedYellow.length; k++) {
        if (dCl < nakedYellow[k].lvl) {
          brokeYellow = true
          lastBroken = nakedYellow[k].lvl
        } else {
          keepY.push(nakedYellow[k])
        }
      }
      nakedYellow = keepY

      const keepC = []
      for (let k = 0; k < nakedCyan.length; k++) {
        if (dCl > nakedCyan[k].lvl) {
          brokeCyan = true
          lastBroken = nakedCyan[k].lvl
        } else {
          keepC.push(nakedCyan[k])
        }
      }
      nakedCyan = keepC

      if (brokeYellow && prevShiftReg !== -1) {
        prevShiftReg = -1
        shiftDnCnt++
        shiftBearSig[barIdx] = 1
      }
      if (brokeCyan && prevShiftReg !== 1) {
        prevShiftReg = 1
        shiftUpCnt++
        shiftBullSig[barIdx] = 1
      }

      // 2) Classify completed day as Yellow (Short-Liq) or Cyan (Long-Liq)
      const zOkS = Number.isFinite(zS) && zS >= inputs.minDailyZ
      const zOkL = Number.isFinite(zL) && zL >= inputs.minDailyZ
      const isYellow =
        inputs.dailyMode === 0 ? (zOkS && (!Number.isFinite(zL) || zS >= zL)) :
        inputs.dailyMode === 1 ? zOkS :
        (Number.isFinite(rkS) && rkS >= inputs.minRankPct && dSlq >= dLlq)
      const isCyan =
        inputs.dailyMode === 0 ? (zOkL && (!Number.isFinite(zS) || zL > zS)) :
        inputs.dailyMode === 1 ? zOkL :
        (Number.isFinite(rkL) && rkL >= inputs.minRankPct && dLlq > dSlq)

      if (isYellow) {
        yCount++
        yCandleSig[barIdx] = 1
        nakedYellow.push({ lvl: dLo, day: fmtDay(daySec) })
        if (nakedYellow.length > 8) nakedYellow.shift()
      }
      if (isCyan) {
        cCount++
        cCandleSig[barIdx] = 1
        nakedCyan.push({ lvl: dHi, day: fmtDay(daySec) })
        if (nakedCyan.length > 8) nakedCyan.shift()
      }

      // 3) Update regime state: BULL (+1), BEAR (-1), or MIXED (0)
      const hasFloorBelow = nakedYellow.length > 0
      const hasCeilAbove = nakedCyan.length > 0
      if (brokeYellow && !brokeCyan) {
        regime = -1
      } else if (brokeCyan && !brokeYellow) {
        regime = 1
      } else if (hasFloorBelow && hasCeilAbove) {
        regime = 0 // MIXED / RANGE between unbroken Yellow Low and unbroken Cyan High
      } else if (hasFloorBelow && !hasCeilAbove) {
        regime = 1
      } else if (hasCeilAbove && !hasFloorBelow) {
        regime = -1
      } else if (prevShiftReg !== 0) {
        regime = prevShiftReg
      }
    }

    // Helper: pick up to 2 nearest unbroken levels (floor <= cl or ceil >= cl fallback newest)
    const pickNearest = (list, count, isFloor, px) => {
      if (list.length === 0) return [NaN, NaN]
      // Prefer newest first, deduplicate within 0.25%
      const out = []
      for (let k = list.length - 1; k >= 0 && out.length < count; k--) {
        const lv = list[k].lvl
        let dup = false
        for (let m = 0; m < out.length; m++) {
          if (Math.abs(out[m] - lv) / Math.max(lv, 1e-9) < 0.0025) dup = true
        }
        if (!dup) out.push(lv)
      }
      return [out[0] !== undefined ? out[0] : NaN, out[1] !== undefined ? out[1] : NaN]
    }

    const maxDistFrac = inputs.maxIntradayDistPct / 100.0
    const showLvl = (lv, px) => Number.isFinite(lv) && lv > 0 && (isDaily || Math.abs(lv - px) / px <= maxDistFrac)
    const tolFrac = inputs.sweepTolPct / 100.0
    const nearLvl = (hi, lo, lv) => Number.isFinite(lv) && lv > 0 && lo <= lv * (1 + tolFrac) && hi >= lv * (1 - tolFrac)

    // Aggregator state (used when !isDaily)
    let curDay = -1, dOp = NaN, dHi = -Infinity, dLo = Infinity, dCl = NaN, dLlq = 0, dSlq = 0, dCnt = 0
    // Intraday watch/trade state
    let wL = false, wLHi = NaN, wLLo = NaN, wLExp = -1
    let wS = false, wSHi = NaN, wSLo = NaN, wSExp = -1
    let inTr = 0, trE = NaN, trS = NaN, trT = NaN, trExp = -1
    let wLCnt = 0, wSCnt = 0, bLCnt = 0, bSCnt = 0

    for (let i = 0; i < n; i++) {
      const tsSec = Math.floor(bar.time[i] / 1000)
      const op = bar.open[i], hi = bar.high[i], lo = bar.low[i], cl = bar.close[i]
      const lv = Number(lRaw[i] || 0), sv = Number(sRaw[i] || 0)
      const llq = Number.isFinite(lv) && lv > 0 ? lv : 0
      const slq = Number.isFinite(sv) && sv > 0 ? sv : 0

      if (isDaily) {
        // Plot levels known BEFORE today's close (zero repaint!)
        const [yl1, yl2] = pickNearest(nakedYellow, 2, true, cl)
        const [ch1, ch2] = pickNearest(nakedCyan, 2, false, cl)
        if (showLvl(yl1, cl)) yLo1Ser[i] = yl1
        if (inputs.showSecondNaked && showLvl(yl2, cl)) yLo2Ser[i] = yl2
        if (showLvl(ch1, cl)) cHi1Ser[i] = ch1
        if (inputs.showSecondNaked && showLvl(ch2, cl)) cHi2Ser[i] = ch2
        if (inputs.showLastBroken && showLvl(lastBroken, cl)) lastBrkSer[i] = lastBroken
        regArr[i] = regime
        // Finalize today's closed bar strictly after plotting prior-known state
        processCompletedDay(tsSec, op, hi, lo, cl, llq, slq, i)
        continue
      }

      // Intraday mode (<1D): finalize previous UTC day BEFORE processing first bar of new UTC day
      const dayKey = tsSec - (tsSec % 86400)
      if (dayKey !== curDay) {
        if (curDay !== -1 && dCnt >= minBarsForFullDay && dHi > dLo) {
          processCompletedDay(curDay, dOp, dHi, dLo, dCl, dLlq, dSlq, i)
        }
        curDay = dayKey; dOp = op; dHi = hi; dLo = lo; dCl = cl; dLlq = llq; dSlq = slq; dCnt = 1
      } else {
        if (hi > dHi) dHi = hi
        if (lo < dLo) dLo = lo
        dCl = cl; dLlq += llq; dSlq += slq; dCnt++
      }

      regArr[i] = regime
      const [yl1, yl2] = pickNearest(nakedYellow, 2, true, cl)
      const [ch1, ch2] = pickNearest(nakedCyan, 2, false, cl)
      if (showLvl(yl1, cl)) yLo1Ser[i] = yl1
      if (inputs.showSecondNaked && showLvl(yl2, cl)) yLo2Ser[i] = yl2
      if (showLvl(ch1, cl)) cHi1Ser[i] = ch1
      if (inputs.showSecondNaked && showLvl(ch2, cl)) cHi2Ser[i] = ch2
      if (inputs.showLastBroken && showLvl(lastBroken, cl)) lastBrkSer[i] = lastBroken

      if (!inputs.enableIntraBos) continue

      // Active trade zone update
      if (inTr !== 0) {
        entSer[i] = trE; slSer[i] = trS; tpSer[i] = trT
        if ((inTr === 1 ? (lo <= trS || hi >= trT) : (hi >= trS || lo <= trT)) || i >= trExp) {
          inTr = 0
        }
      }

      // Check BOS entries BEFORE arming a new watch on same bar
      if (wL) {
        trigSer[i] = wLHi
        if (cl > wLHi) {
          bosLSig[i] = 1; bLCnt++
          const risk = Math.max(atr[i] * 0.5, cl - (wLLo - atr[i] * inputs.slPadAtr))
          inTr = 1; trE = cl; trS = cl - risk; trT = cl + risk * inputs.tpR; trExp = i + inputs.maxHoldBars
          entSer[i] = trE; slSer[i] = trS; tpSer[i] = trT
          wL = false
        } else if (i >= wLExp || cl < wLLo - atr[i] * 0.75) {
          wL = false
        }
      }
      if (wS) {
        if (!wL) trigSer[i] = wSLo
        if (cl < wSLo) {
          bosSSig[i] = 1; bSCnt++
          const risk = Math.max(atr[i] * 0.5, (wSHi + atr[i] * inputs.slPadAtr) - cl)
          inTr = -1; trE = cl; trS = cl + risk; trT = cl - risk * inputs.tpR; trExp = i + inputs.maxHoldBars
          entSer[i] = trE; slSer[i] = trS; tpSer[i] = trT
          wS = false
        } else if (i >= wSExp || cl > wSHi + atr[i] * 0.75) {
          wS = false
        }
      }

      // Regime gating for 30m setups
      const allowL = !inputs.onlyWithRegime || regime === 1 || (inputs.allowMixedBothSides && regime === 0)
      const allowS = !inputs.onlyWithRegime || regime === -1 || (inputs.allowMixedBothSides && regime === 0)

      // Check touch/sweep of naked 1D levels (or last broken S/R)
      const hitFloor = (showLvl(yl1, cl) && nearLvl(hi, lo, yl1)) || (inputs.showSecondNaked && showLvl(yl2, cl) && nearLvl(hi, lo, yl2)) || (inputs.showLastBroken && showLvl(lastBroken, cl) && nearLvl(hi, lo, lastBroken))
      const hitCeil  = (showLvl(ch1, cl) && nearLvl(hi, lo, ch1)) || (inputs.showSecondNaked && showLvl(ch2, cl) && nearLvl(hi, lo, ch2)) || (inputs.showLastBroken && showLvl(lastBroken, cl) && nearLvl(hi, lo, lastBroken))

      const lz = lZIntra[i], sz = sZIntra[i]
      if (!wL && allowL && hitFloor && Number.isFinite(lz) && lz >= inputs.minIntraZ) {
        wL = true; wLHi = hi; wLLo = lo; wLExp = i + inputs.ttlBars
        watchLSig[i] = 1; barMark[i] = 1; wLCnt++
      }
      if (!wS && allowS && hitCeil && Number.isFinite(sz) && sz >= inputs.minIntraZ) {
        wS = true; wSHi = hi; wSLo = lo; wSExp = i + inputs.ttlBars
        watchSSig[i] = 1; barMark[i] = 2; wSCnt++
      }
    }

    // Subtle regime tint
    if (inputs.showRegimeBg) {
      bgcolor((i) => {
        const r = regArr[i]
        if (r === 1) return '#00e6760f'  // BULL
        if (r === -1) return '#ff52520f' // BEAR
        if (r === 0) return '#ffca280e'  // MIXED / RANGE
        return null
      })
    }

    if (!isDaily && inputs.highlightSpikes) {
      barcolor((i) => {
        if (barMark[i] === 1) return '#00e5ff'
        if (barMark[i] === 2) return '#ffea00'
        return null
      })
    }

    // Naked Daily Levels
    plot(yLo1Ser, { title: 'Naked Yellow Low 1 (Bull Floor)', style: 'stepline', color: '#ffea00', lineWidth: 2 })
    if (inputs.showSecondNaked) {
      plot(yLo2Ser, { title: 'Naked Yellow Low 2', style: 'stepline', color: '#ffd54f99', lineWidth: 1 })
    }
    plot(cHi1Ser, { title: 'Naked Cyan High 1 (Bear Ceil)', style: 'stepline', color: '#00e5ff', lineWidth: 2 })
    if (inputs.showSecondNaked) {
      plot(cHi2Ser, { title: 'Naked Cyan High 2', style: 'stepline', color: '#4dd0e199', lineWidth: 1 })
    }
    if (inputs.showLastBroken) {
      plot(lastBrkSer, { title: 'Last Broken S/R', style: 'stepline', color: '#7c4dff99', lineWidth: 1 })
    }

    if (inputs.showDailyDots && isDaily) {
      plotshape(yCandleSig, { title: 'Yellow S-Liq Day', shape: 'circle', location: 'below', size: 'tiny', color: '#ffea00', text: 'Y' })
      plotshape(cCandleSig, { title: 'Cyan L-Liq Day', shape: 'circle', location: 'above', size: 'tiny', color: '#00e5ff', text: 'C' })
    }
    if (inputs.showShiftMarks) {
      plotshape(shiftBullSig, { title: 'Regime Shift BULL', shape: 'triangleUp', location: 'bottom', size: 'small', color: '#00e676', text: 'SHIFT+' })
      plotshape(shiftBearSig, { title: 'Regime Shift BEAR', shape: 'triangleDown', location: 'top', size: 'small', color: '#ff5252', text: 'SHIFT-' })
    }

    if (!isDaily && inputs.enableIntraBos) {
      plot(trigSer, { title: 'BOS Trigger', style: 'stepline', color: '#ffd54f', lineWidth: 1 })
      plotshape(watchLSig, { title: 'Long Sweep Watch', shape: 'diamond', location: 'below', size: 'tiny', color: '#00e5ff', text: 'LW' })
      plotshape(watchSSig, { title: 'Short Sweep Watch', shape: 'diamond', location: 'above', size: 'tiny', color: '#ffea00', text: 'SW' })
      plotshape(bosLSig, { title: 'Long BOS Entry', shape: 'triangleUp', location: 'below', size: 'small', color: '#00e676', text: 'L BOS' })
      plotshape(bosSSig, { title: 'Short BOS Entry', shape: 'triangleDown', location: 'above', size: 'small', color: '#ff5252', text: 'S BOS' })
      if (inputs.showZones) {
        const pEnt = plot(entSer, { title: 'BOS Entry', style: 'stepline', color: '#ffffffaa', lineWidth: 1 })
        const pSl = plot(slSer, { title: 'BOS SL', style: 'stepline', color: '#ff5252cc', lineWidth: 1 })
        const pTp = plot(tpSer, { title: 'BOS TP', style: 'stepline', color: '#00e676cc', lineWidth: 1 })
        fill(pEnt, pSl, { color: color.new('#ff5252', 88) })
        fill(pEnt, pTp, { color: color.new('#00e676', 88) })
      }
    }

    const rName = regime === 1 ? 'BULL' : regime === -1 ? 'BEAR' : regime === 0 ? 'MIXED' : 'WARMUP'
    const yList = nakedYellow.slice(-3).map((o) => o.day + ':' + o.lvl.toFixed(1)).join(',')
    const cList = nakedCyan.slice(-3).map((o) => o.day + ':' + o.lvl.toFixed(1)).join(',')
    log(
      info.symbol,
      (isDaily ? '1D' : barSec + 's'),
      'days=' + daysDone,
      'regime=' + rName,
      'Y=' + yCount + ' C=' + cCount,
      'shift(+/-)=' + shiftUpCnt + '/' + shiftDnCnt,
      'nakedY=[' + yList + ']',
      'nakedC=[' + cList + ']',
      'lastBrk=' + (Number.isFinite(lastBroken) ? lastBroken.toFixed(1) : 'none'),
      (isDaily ? '' : 'W=' + wLCnt + '/' + wSCnt + ' BOS=' + bLCnt + '/' + bSCnt)
    )
  },
})
