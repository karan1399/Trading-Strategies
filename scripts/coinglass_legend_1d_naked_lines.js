// CoinGlass Legend Custom Indicator: 1D Naked Unbreached Liq Rays
// Draws true, solid, zero-clutter HORIZONTAL RAYS starting at each unbreached 1D liquidation candle
// and extending rightward to the live bar (nothing drawn to the left, zero step jumps, zero dots, zero tint).
//
// How true rays work in Legend DSL:
//   Each selected unbreached level gets its own plot(raySer, { style: 'stepline' }) where values before
//   the origin candle timestamp are NaN and values from the origin candle to n-1 equal the exact price.
//
// Rules (strictly completed UTC 1D candles):
//   - Resistance (above): 1D Long-Liq candle HIGH never closed above (wick rejections allowed if breachMode=0).
//   - Support (below):    1D Short-Liq candle LOW never closed below (wick rejections allowed if breachMode=0).
//   - minAgeDays=2 skips fresh 1-2 day chop noise (e.g. drops weak 12-25: 49,072.8*).
//   - All rays are uniform SOLID lines by default (toggle dashTested if you ever want wick-tested dashed).
//
// Works identically on 1D and intraday charts (30m/15m/5m/1h/4h). Keep :3058 in DRY ONLY.

export default indicator({
  title: '1D Naked Unbreached Liq Rays',
  overlay: true,
  channels: ['liquidation.aggregated'],
  inputs: {
    detectMode: input.int(0, { title: 'Liq Filter (0=Rank% OR Z, 1=Rank% only, 2=Z only)', min: 0, max: 2 }),
    breachMode: input.int(0, { title: 'Breach (0=1D Close, 1=Any Wick)', min: 0, max: 1 }),
    lookbackDays: input.int(60, { title: '1D Lookback Days', min: 10, max: 300 }),
    minWarmupDays: input.int(10, { title: '1D Min Warmup Days', min: 5, max: 30 }),
    minRankPct: input.float(72.0, { title: 'Min 1D Liq Rank (%)', min: 50.0, max: 98.0 }),
    minLiqZ: input.float(1.25, { title: 'Min 1D Liq Z-Score', min: 0.5, max: 4.0 }),
    minDomRatio: input.float(1.50, { title: 'Min Dominant Side Ratio (L/S or S/L)', min: 1.0, max: 5.0 }),
    minAgeDays: input.int(2, { title: 'Min Age Days (skip fresh chop)', min: 0, max: 14 }),
    maxPerSide: input.int(4, { title: 'Max Rays Per Side (Above / Below)', min: 1, max: 6 }),
    maxDistPct: input.float(35.0, { title: 'Max Distance From Price (%)', min: 5.0, max: 100.0 }),
    dedupPct: input.float(0.10, { title: 'Merge Rays Closer Than (%)', min: 0.0, max: 3.0 }),
    usePinnedIntraday: input.bool(true, { title: 'Merge Pinned 1D Backfill (Keep CoinGlass + Older Rays)' }),
    dashTested: input.bool(false, { title: 'Dashed If Wick-Tested (off = all solid)' }),
    showIntradayBreak: input.bool(false, { title: 'Show Intraday-Broken Rays (IB-R/IB-S Amber Dashed)' }),
    showNearestZone: input.bool(true, { title: 'Show Nearest R/S ±0.15% Zone Band' }),
    showBrokenFlips: input.bool(false, { title: 'Show Dashed Broken S/R Flips (visual / fakeout watch)' }),
    maxBrokenPerSide: input.int(2, { title: 'Max Dashed Flips Per Side', min: 1, max: 3 }),
    maxBrokenAgeDays: input.int(10, { title: 'Max Broken Flip Age (days)', min: 2, max: 30 }),
    showBearBosWatch: input.bool(false, { title: '30m Short BOS-SW3 Watch (off = 1D levels only)' }),
    bosMinZ: input.float(1.75, { title: 'BOS-S Short Liq Min Z', min: 0.5, max: 5.0 }),
    colorCandlesOn1D: input.bool(true, { title: 'Color 1D Spike Candles (Yellow S / Cyan L)' }),
    resColor: input.color('#448aff', { title: 'Resistance Ray Color (L-Liq High)' }),
    supColor: input.color('#ffea00', { title: 'Support Ray Color (S-Liq Low)' }),
    lineWidth: input.int(1, { title: 'Ray Width', min: 1, max: 4 }),
  },
  requests: () => ({ liq: request.coinglass('liquidation.aggregated') }),
  compute({ bar, data, inputs, info, n }) {
    if (n < 5) return

    // 1. Detect timeframe in seconds
    let barSec = 86400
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

    // 2. Build completed UTC 1D candles (exclude still-forming live daily bar)
    const days = []
    if (isDaily) {
      const end = n - 1
      for (let i = 0; i < end; i++) {
        const lv = Number(lRaw[i] || 0)
        const sv = Number(sRaw[i] || 0)
        days.push({
          t: Math.floor(bar.time[i] / 1000),
          dayStart: Math.floor(bar.time[i] / 1000) - (Math.floor(bar.time[i] / 1000) % 86400),
          hi: bar.high[i],
          lo: bar.low[i],
          cl: bar.close[i],
          llq: Number.isFinite(lv) && lv > 0 ? lv : 0,
          slq: Number.isFinite(sv) && sv > 0 ? sv : 0,
        })
      }
    } else {
      let curDay = -1, dHi = -Infinity, dLo = Infinity, dCl = NaN, dLlq = 0, dSlq = 0, dCnt = 0
      for (let i = 0; i < n; i++) {
        const tsSec = Math.floor(bar.time[i] / 1000)
        const dayKey = tsSec - (tsSec % 86400)
        const lv = Number(lRaw[i] || 0)
        const sv = Number(sRaw[i] || 0)
        const llq = Number.isFinite(lv) && lv > 0 ? lv : 0
        const slq = Number.isFinite(sv) && sv > 0 ? sv : 0
        if (dayKey !== curDay) {
          if (curDay !== -1 && dCnt >= minBarsForFullDay && dHi > dLo) {
            days.push({ t: curDay, dayStart: curDay, hi: dHi, lo: dLo, cl: dCl, llq: dLlq, slq: dSlq })
          }
          curDay = dayKey; dHi = bar.high[i]; dLo = bar.low[i]; dCl = bar.close[i]; dLlq = llq; dSlq = slq; dCnt = 1
        } else {
          if (bar.high[i] > dHi) dHi = bar.high[i]
          if (bar.low[i] < dLo) dLo = bar.low[i]
          dCl = bar.close[i]; dLlq += llq; dSlq += slq; dCnt++
        }
      }
    }

    const dLen = days.length
    const rawSym = String((info && info.symbol) || '').toUpperCase().replace(/[^A-Z0-9]/g, '')
    const baseSym = rawSym.replace(/(USDT|USD|PERP)$/i, '')
    const pinnedEnt = (inputs.usePinnedIntraday && typeof PINNED_1D === 'object')
      ? (PINNED_1D[rawSym] || PINNED_1D[baseSym] || null)
      : null

    if (!pinnedEnt && dLen < inputs.lookbackDays + 15) {
      const warnSer = series.make(n)
      warnSer[n - 1] = bar.close[n - 1]
      plot(warnSer, {
        title: 'LTF d=' + dLen + '<' + (inputs.lookbackDays + 15) + ' (auto-preload)',
        style: 'stepline',
        color: '#ff980000',
        lineWidth: 1,
      })
    }
    if (!pinnedEnt && dLen < inputs.minWarmupDays + 2) {
      log(info.symbol, 'need more 1D history, days=' + dLen)
      return
    }

    // 3. Causal rolling stats over prior completed days (posmed_log1p_z = exact parity with Z_Score_Liquidation)
    const calcZ = (rawArr, idx, win, minW) => {
      if (idx < minW) return NaN
      const st = Math.max(0, idx - win)
      const pos = []
      let hc = 0
      for (let k = st; k < idx; k++) {
        const v = rawArr[k]
        if (Number.isFinite(v) && v >= 0) {
          hc++
          if (v > 0) pos.push(v)
        }
      }
      if (hc < minW || pos.length < Math.min(10, minW)) return NaN
      pos.sort((a, b) => a - b)
      const pm = pos.length >> 1
      const medPos = (pos.length & 1) === 1 ? pos[pm] : 0.5 * (pos[pm - 1] + pos[pm])
      const invS = 1 / Math.max(1, medPos)
      let s1 = 0, s2 = 0
      for (let k = 0; k < pos.length; k++) {
        const y = Math.log1p(pos[k] * invS)
        s1 += y
        s2 += y * y
      }
      const mu = s1 / hc
      const vr = s2 / hc - mu * mu
      const sd = Math.max(0.15, Math.sqrt(vr > 0 ? vr : 0))
      return (Math.log1p(rawArr[idx] * invS) - mu) / sd
    }
    const calcRank = (arr, idx, win, minW) => {
      if (idx < minW) return NaN
      const st = Math.max(0, idx - win)
      let le = 0
      for (let k = st; k < idx; k++) if (arr[k] <= arr[idx]) le++
      return (le / (idx - st)) * 100.0
    }
    const fmtDay = (sec) => {
      const d = new Date(sec * 1000)
      return String(d.getUTCMonth() + 1).padStart(2, '0') + '-' + String(d.getUTCDate()).padStart(2, '0')
    }

    const rawL = new Float64Array(dLen)
    const rawS = new Float64Array(dLen)
    const yL = new Float64Array(dLen)
    const yS = new Float64Array(dLen)
    for (let i = 0; i < dLen; i++) {
      rawL[i] = days[i].llq
      rawS[i] = days[i].slq
      yL[i] = Math.log1p(days[i].llq)
      yS[i] = Math.log1p(days[i].slq)
    }

    // 4. Collect unbreached 1D ray origins:
    //    ALWAYS compute live CoinGlass 1D rays from loaded completed days (so 12-07 834.99 etc. never vanish on 30m),
    //    AND merge PINNED_1D backfill for older levels outside the chart's loaded window (zero strategy impact).
    let resLevels = []
    let supLevels = []
    let flipSup = []
    let flipRes = []
    const lSpikeDay = new Uint8Array(dLen)
    const sSpikeDay = new Uint8Array(dLen)
    let sidePx = dLen > 0 ? days[dLen - 1].cl : bar.close[n - 1]
    const mergeUnique = (dst, src) => {
      for (let k = 0; k < src.length; k++) {
        const cand = src[k]
        // Dedup ONLY near-identical float representations of the same level (<0.02%), never distinct nearby origins (let pickClean select outermost)
        const dup = dst.some((o) =>
          Math.abs(o.lvl - cand.lvl) / Math.max(cand.lvl, 1e-9) < 0.0002 &&
          Math.abs((o.startSec || 0) - (cand.startSec || 0)) <= 86400
        )
        if (!dup) dst.push(cand)
      }
    }

    if ((!pinnedEnt && dLen >= inputs.minWarmupDays + 2) || dLen >= inputs.lookbackDays + 15) {
      for (let i = 0; i < dLen; i++) {
        const d = days[i]

        flipSup = flipSup.filter((f) => (i - f.brkIdx) <= inputs.maxBrokenAgeDays && d.cl >= f.lvl)
        flipRes = flipRes.filter((f) => (i - f.brkIdx) <= inputs.maxBrokenAgeDays && d.cl <= f.lvl)

        const nextRes = []
        for (let k = 0; k < resLevels.length; k++) {
          const o = resLevels[k]
          const breached = inputs.breachMode === 0 ? (d.cl > o.lvl) : (d.hi >= o.lvl)
          if (!breached) {
            if (d.hi >= o.lvl) o.tested = true
            nextRes.push(o)
          } else {
            flipSup.push({ lvl: o.lvl, startSec: d.dayStart, brkIdx: i, day: o.day, tested: false })
          }
        }
        resLevels = nextRes

        const nextSup = []
        for (let k = 0; k < supLevels.length; k++) {
          const o = supLevels[k]
          const breached = inputs.breachMode === 0 ? (d.cl < o.lvl) : (d.lo <= o.lvl)
          if (!breached) {
            if (d.lo <= o.lvl) o.tested = true
            nextSup.push(o)
          } else {
            flipRes.push({ lvl: o.lvl, startSec: d.dayStart, brkIdx: i, day: o.day, tested: false })
          }
        }
        supLevels = nextSup

        const zL = calcZ(rawL, i, inputs.lookbackDays, inputs.minWarmupDays)
        const zS = calcZ(rawS, i, inputs.lookbackDays, inputs.minWarmupDays)
        const rkL = calcRank(yL, i, inputs.lookbackDays, inputs.minWarmupDays)
        const rkS = calcRank(yS, i, inputs.lookbackDays, inputs.minWarmupDays)

        const lDom = d.llq >= d.slq * inputs.minDomRatio
        const sDom = d.slq >= d.llq * inputs.minDomRatio
        const lPass =
          inputs.detectMode === 0 ? (lDom && ((Number.isFinite(rkL) && rkL >= inputs.minRankPct) || (Number.isFinite(zL) && zL >= inputs.minLiqZ))) :
          inputs.detectMode === 1 ? (lDom && Number.isFinite(rkL) && rkL >= inputs.minRankPct) :
          (lDom && Number.isFinite(zL) && zL >= inputs.minLiqZ)
        const sPass =
          inputs.detectMode === 0 ? (sDom && ((Number.isFinite(rkS) && rkS >= inputs.minRankPct) || (Number.isFinite(zS) && zS >= inputs.minLiqZ))) :
          inputs.detectMode === 1 ? (sDom && Number.isFinite(rkS) && rkS >= inputs.minRankPct) :
          (sDom && Number.isFinite(zS) && zS >= inputs.minLiqZ)

        if (lPass) lSpikeDay[i] = 1
        if (sPass) sSpikeDay[i] = 1
        if (lPass && (dLen - 1 - i) >= inputs.minAgeDays) {
          resLevels.push({ lvl: d.hi, startSec: d.dayStart, day: fmtDay(d.t), tested: false })
        }
        if (sPass && (dLen - 1 - i) >= inputs.minAgeDays) {
          supLevels.push({ lvl: d.lo, startSec: d.dayStart, day: fmtDay(d.t), tested: false })
        }
      }

      if (isDaily && inputs.colorCandlesOn1D) {
        barcolor((i) => {
          if (i >= dLen) return null
          const s = sSpikeDay[i] === 1
          const l = lSpikeDay[i] === 1
          if (s && l) return '#ff9800'
          if (s) return '#ffeb3b'
          if (l) return '#00e5ff'
          return null
        })
      }
    }

    if (pinnedEnt) {
      let pinRes = (pinnedEnt.r || []).map((x) => ({ lvl: x[0], startSec: x[1], day: x[2], tested: !!x[3] }))
      let pinSup = (pinnedEnt.s || []).map((x) => ({ lvl: x[0], startSec: x[1], day: x[2], tested: !!x[3] }))
      let pinFlipRes = (pinnedEnt.fr || []).map((x) => ({ lvl: x[0], startSec: x[1], brkIdx: 0, day: x[2], tested: false }))
      let pinFlipSup = (pinnedEnt.fs || []).map((x) => ({ lvl: x[0], startSec: x[1], brkIdx: 0, day: x[2], tested: false }))
      if (Number.isFinite(pinnedEnt.c) && pinnedEnt.c > 0 && (dLen === 0 || days[dLen - 1].dayStart <= PINNED_AS_OF_DAY)) sidePx = pinnedEnt.c

      // Verify pinned levels against ALL loaded completed UTC 1D closes strictly after each level's origin
      let postStep = 0
      for (let i = 0; i < dLen; i++) {
        const d = days[i]
        if (d.dayStart > PINNED_AS_OF_DAY) {
          postStep++
          sidePx = d.cl
          pinFlipSup = pinFlipSup.filter((f) => (postStep - f.brkIdx) <= inputs.maxBrokenAgeDays && d.cl >= f.lvl)
          pinFlipRes = pinFlipRes.filter((f) => (postStep - f.brkIdx) <= inputs.maxBrokenAgeDays && d.cl <= f.lvl)
        }
        const nextRes = []
        for (let k = 0; k < pinRes.length; k++) {
          const o = pinRes[k]
          if (d.dayStart <= o.startSec) { nextRes.push(o); continue }
          const breached = inputs.breachMode === 0 ? (d.cl > o.lvl) : (d.hi >= o.lvl)
          if (!breached) { if (d.hi >= o.lvl) o.tested = true; nextRes.push(o) }
          else if (d.dayStart > PINNED_AS_OF_DAY) pinFlipSup.push({ lvl: o.lvl, startSec: d.dayStart, brkIdx: postStep, day: o.day, tested: false })
        }
        pinRes = nextRes
        const nextSup = []
        for (let k = 0; k < pinSup.length; k++) {
          const o = pinSup[k]
          if (d.dayStart <= o.startSec) { nextSup.push(o); continue }
          const breached = inputs.breachMode === 0 ? (d.cl < o.lvl) : (d.lo <= o.lvl)
          if (!breached) { if (d.lo <= o.lvl) o.tested = true; nextSup.push(o) }
          else if (d.dayStart > PINNED_AS_OF_DAY) pinFlipRes.push({ lvl: o.lvl, startSec: d.dayStart, brkIdx: postStep, day: o.day, tested: false })
        }
        pinSup = nextSup
      }
      mergeUnique(resLevels, pinRes)
      mergeUnique(supLevels, pinSup)
      mergeUnique(flipRes, pinFlipRes)
      mergeUnique(flipSup, pinFlipSup)
    }

    // 5. Pick nearest unbreached ray ZONES above & below last COMPLETED 1D close (no live-tick flicker!)
    // Within each dedupPct zone, keep the OUTERMOST origin (lowest SUP / highest RES; earliest on tie)
    // so a later retest (e.g. LINK 12-22: 7.470) never hides the deeper origin shelf (12-18: 7.450).
    const lastPx = bar.close[n - 1]
    const maxDistFrac = inputs.maxDistPct / 100.0
    const dedupFrac = inputs.dedupPct / 100.0

    const pickClean = (list, wantAbove) => {
      const filtered = []
      for (let k = 0; k < list.length; k++) {
        const o = list[k]
        if (Math.abs(o.lvl - sidePx) / sidePx > maxDistFrac) continue
        if (wantAbove && o.lvl < sidePx) continue
        if (!wantAbove && o.lvl > sidePx) continue
        filtered.push(o)
      }
      filtered.sort((a, b) => Math.abs(a.lvl - sidePx) - Math.abs(b.lvl - sidePx))
      const out = []
      for (let k = 0; k < filtered.length; k++) {
        const cand = filtered[k]
        let matchIdx = -1
        for (let m = 0; m < out.length; m++) {
          if (Math.abs(out[m].lvl - cand.lvl) / Math.max(cand.lvl, 1e-9) < dedupFrac) {
            matchIdx = m
            break
          }
        }
        if (matchIdx >= 0) {
          const cur = out[matchIdx]
          const better = wantAbove
            ? (cand.lvl > cur.lvl || (cand.lvl === cur.lvl && cand.startSec < cur.startSec))
            : (cand.lvl < cur.lvl || (cand.lvl === cur.lvl && cand.startSec < cur.startSec))
          if (better) out[matchIdx] = cand
        } else if (out.length < inputs.maxPerSide) {
          out.push(cand)
        }
      }
      return out
    }

    const curHi = bar.high[n - 1]
    const curLo = bar.low[n - 1]
    const lastCompStart = dLen > 0 ? days[dLen - 1].dayStart : PINNED_AS_OF_DAY
    const todayStartSec = (pinnedEnt ? Math.max(lastCompStart, PINNED_AS_OF_DAY) : lastCompStart) + 86400
    let todayHi = curHi
    let todayLo = curLo
    let todayMaxCl = lastPx
    let todayMinCl = lastPx
    if (!isDaily) {
      for (let i = n - 1; i >= 0; i--) {
        const tsSec = Math.floor(bar.time[i] / 1000)
        if (tsSec < todayStartSec) break
        if (bar.high[i] > todayHi) todayHi = bar.high[i]
        if (bar.low[i] < todayLo) todayLo = bar.low[i]
        if (i < n - 1) {
          if (bar.close[i] > todayMaxCl) todayMaxCl = bar.close[i]
          if (bar.close[i] < todayMinCl) todayMinCl = bar.close[i]
        }
      }
    }
    const topRes = pickClean(resLevels, true)
    const botSup = pickClean(supLevels, false)

    // Binary search first bar index with timestamp >= startSec (O(log n))
    const findStartIdx = (startSec) => {
      let lo = 0, hi = n
      while (lo < hi) {
        const mid = (lo + hi) >> 1
        if (Math.floor(bar.time[mid] / 1000) < startSec) lo = mid + 1
        else hi = mid
      }
      return lo
    }

    // 6. Plot modern 4-state horizontal RAYs:
    //    - Solid: unbreached 1D naked ray (R / S)
    //    - Amber 2px Dashed: intraday-broken today before 00:00Z close (IB-R / IB-S)
    //    - Faded Dashed: confirmed 1D-close broken flip <=10d (F-R / F-S)
    //    - Red Dashed: shadow-only 30m Short BOS-SW3 trigger (BOS-S)
    const drawRay = (o, colorHex, prefix, isTested, forceDash = false, withZone = false, widthOverride = 0) => {
      const ser = series.make(n)
      const startIdx = findStartIdx(o.startSec)
      for (let i = startIdx; i < n; i++) ser[i] = o.lvl
      const opts = {
        title: prefix + ' ' + o.day,
        style: 'stepline',
        color: colorHex,
        lineWidth: widthOverride > 0 ? widthOverride : inputs.lineWidth,
      }
      if (forceDash || (inputs.dashTested && isTested)) opts.lineStyle = 'dashed'
      const pMain = plot(ser, opts)
      if (withZone && startIdx < n && typeof fill === 'function') {
        const up = series.make(n)
        const dn = series.make(n)
        const hiZ = o.lvl * 1.0015
        const loZ = o.lvl * 0.9985
        for (let i = startIdx; i < n; i++) { up[i] = hiZ; dn[i] = loZ }
        const pUp = plot(up, { title: '', style: 'stepline', color: '#00000000', lineWidth: 1 })
        const pDn = plot(dn, { title: '', style: 'stepline', color: '#00000000', lineWidth: 1 })
        fill(pUp, pDn, { color: color.new(colorHex, 90) })
      }
      return pMain
    }

    for (let k = 0; k < topRes.length; k++) {
      const o = topRes[k]
      const intraBrk = inputs.showIntradayBreak && (lastPx > o.lvl || todayMaxCl > o.lvl)
      const tested = o.tested || todayHi >= o.lvl
      drawRay(
        o,
        intraBrk ? '#ff9800' : inputs.resColor,
        intraBrk ? 'IB-R' : 'R',
        tested,
        intraBrk,
        inputs.showNearestZone && k === 0 && !intraBrk,
        intraBrk ? Math.max(2, inputs.lineWidth) : 0
      )
    }
    for (let k = 0; k < botSup.length; k++) {
      const o = botSup[k]
      const intraBrk = inputs.showIntradayBreak && (lastPx < o.lvl || todayMinCl < o.lvl)
      const tested = o.tested || todayLo <= o.lvl
      drawRay(
        o,
        intraBrk ? '#ff9800' : inputs.supColor,
        intraBrk ? 'IB-S' : 'S',
        tested,
        intraBrk,
        inputs.showNearestZone && k === 0 && !intraBrk,
        intraBrk ? Math.max(2, inputs.lineWidth) : 0
      )
    }

    if (inputs.showBrokenFlips) {
      const pickFlip = (list, wantAbove) => {
        const filt = list.filter((o) =>
          Math.abs(o.lvl - sidePx) / sidePx <= maxDistFrac &&
          (wantAbove ? o.lvl >= sidePx : o.lvl <= sidePx)
        )
        filt.sort((a, b) => Math.abs(a.lvl - sidePx) - Math.abs(b.lvl - sidePx))
        const out = []
        for (let k = 0; k < filt.length && out.length < inputs.maxBrokenPerSide; k++) {
          const cand = filt[k]
          const nearSolid = (wantAbove ? topRes : botSup).some((s) => Math.abs(s.lvl - cand.lvl) / Math.max(cand.lvl, 1e-9) < dedupFrac)
          if (!nearSolid && out.every((m) => Math.abs(m.lvl - cand.lvl) / Math.max(cand.lvl, 1e-9) >= dedupFrac)) {
            out.push(cand)
          }
        }
        return out
      }
      const withAlpha = (c, aa) => (typeof c === 'string' && /^#[0-9a-fA-F]{6}$/.test(c) ? c + aa : c)
      const bRes = pickFlip(flipRes, true)
      const bSup = pickFlip(flipSup, false)
      for (let k = 0; k < bRes.length; k++) drawRay(bRes[k], withAlpha(inputs.resColor, '99'), 'F-R', false, true)
      for (let k = 0; k < bSup.length; k++) drawRay(bSup[k], withAlpha(inputs.supColor, '99'), 'F-S', false, true)
    }

    // 7. Shadow-only 30m Short BOS-SW3 Watch (winner from 407-asset 5M-exact audit: +236.0R, day_t=+2.46)
    // Fires when price sweeps an unbreached 1D RES ray with 30m Short-Liq Z > bosMinZ and closes back < lvl.
    // Draws ONE dashed trigger ray at min(low[i-3..i-1]); invalidates if close > sweep_hi or age > 16 bars.
    if (inputs.showBearBosWatch && !isDaily && barSec >= 900 && barSec <= 3600 && topRes.length > 0 && n > 60) {
      let activeBos = null
      const bosWin = Math.min(288, Math.max(48, Math.round(288 * (1800 / barSec))))
      const scanFrom = Math.max(48, n - 96)
      for (let i = scanFrom; i < n - 1; i++) {
        if (activeBos) {
          if (i > activeBos.exp || bar.close[i] > activeBos.inv) {
            activeBos = null
          }
        }
        const hiI = bar.high[i]
        const clI = bar.close[i]
        const tsI = Math.floor(bar.time[i] / 1000)
        for (let k = 0; k < topRes.length; k++) {
          const r = topRes[k]
          if (tsI < r.startSec) continue
          if (hiI >= r.lvl * 0.9985 && clI < r.lvl) {
            const sv = Number(sRaw[i] || 0)
            if (!Number.isFinite(sv) || sv <= 0) continue
            const zS = calcZ(sRaw, i, bosWin, 48)
            if (Number.isFinite(zS) && zS > inputs.bosMinZ) {
              const sw3 = Math.min(bar.low[i - 3], bar.low[i - 2], bar.low[i - 1])
              if (sw3 < clI) {
                activeBos = { lvl: sw3, startIdx: i, inv: hiI, exp: i + 16, rday: r.day }
              }
            }
          }
        }
      }
      if (activeBos) {
        const bSer = series.make(n)
        for (let i = activeBos.startIdx; i < n; i++) bSer[i] = activeBos.lvl
        plot(bSer, {
          title: 'BOS-S ' + activeBos.rday,
          style: 'stepline',
          color: '#ff5252',
          lineStyle: 'dashed',
          lineWidth: Math.max(1, inputs.lineWidth),
        })
      }
    }

    const rLog = topRes.map((o) => o.day + ':' + o.lvl.toFixed(1)).join(', ')
    const sLog = botSup.map((o) => o.day + ':' + o.lvl.toFixed(1)).join(', ')
    log(
      info.symbol,
      (isDaily ? '1D' : barSec + 's'),
      pinnedEnt ? 'PINNED' : 'days=' + dLen,
      'px=' + lastPx.toFixed(1),
      'RES=[' + rLog + ']',
      'SUP=[' + sLog + ']'
    )
  },
})

// <PINNED_1D_START>
const PINNED_AS_OF_DAY = 1798416000
const PINNED_1D = {"1000BONK":{"c":0.001871,"r":[[0.002094,1796342400,"12-04",0],[0.002147,1796256000,"12-03",0],[0.00231,1795132800,"11-20",1],[0.002713,1794614400,"11-14",0],[0.003075,1793836800,"11-05",0],[0.003266,1793232000,"10-29",0]],"s":[[0.00181,1797465600,"12-17",0],[0.001736,1796515200,"12-06",0]],"fr":[[0.001961,1798243200,"12-25"]],"fs":[]},"1000PEPE":{"c":0.003752,"r":[[0.003874,1798329600,"12-27",0],[0.004445,1794614400,"11-14",0],[0.00462,1794441600,"11-12",1],[0.005463,1768780800,"01-19",1],[0.005522,1794355200,"11-11",0],[0.005687,1793232000,"10-29",0]],"s":[[0.003717,1797552000,"12-18",1],[0.003629,1797465600,"12-17",0],[0.003005,1796515200,"12-06",0],[0.002567,1787097600,"08-19",1],[0.002551,1786924800,"08-17",1],[0.00243,1783036800,"07-03",0]],"fr":[],"fs":[]},"1000SHIB":{"c":0.003082,"r":[[0.003312,1797206400,"12-14",1],[0.003553,1796342400,"12-04",0],[0.00364,1796256000,"12-03",0],[0.003809,1795132800,"11-20",1],[0.004266,1794614400,"11-14",0],[0.004368,1794528000,"11-13",0]],"s":[[0.003066,1797465600,"12-17",1],[0.002989,1796515200,"12-06",0]],"fr":[],"fs":[]},"AAVE":{"c":97.11,"r":[[101.7,1795219200,"11-21",1],[104.97,1795132800,"11-20",1],[115.39,1794528000,"11-13",0],[120.81,1794441600,"11-12",0],[132.31,1794096000,"11-08",1],[132.44,1794268800,"11-10",0]],"s":[[91.48,1798070400,"12-24",1],[90.88,1797552000,"12-18",1],[86.19,1797465600,"12-17",0],[84.58,1796688000,"12-08",1],[76.13,1796515200,"12-06",0],[71.1,1782259200,"06-24",1]],"fr":[],"fs":[]},"ADA":{"c":0.1234,"r":[[0.143,1796342400,"12-04",0],[0.1459,1796256000,"12-03",0],[0.1531,1795132800,"11-20",1],[0.1689,1794614400,"11-14",0],[0.1755,1794441600,"11-12",1],[0.1817,1794096000,"11-08",1]],"s":[[0.1199,1797465600,"12-17",0]],"fr":[[0.1311,1797811200,"12-19"]],"fs":[]},"ALGO":{"c":0.10654,"r":[[0.11414,1796688000,"12-08",1],[0.11608,1797724800,"12-20",0],[0.12663,1796601600,"12-07",0],[0.13355,1791763200,"10-12",1],[0.13361,1790899200,"10-02",1],[0.137,1768435200,"01-15",1]],"s":[[0.09512,1797465600,"12-17",1],[0.09049,1797292800,"12-15",0],[0.07451,1795392000,"11-23",0]],"fr":[],"fs":[]},"AMD":{"c":483.43,"r":[[535.55,1794787200,"11-16",1],[555.81,1795046400,"11-19",0],[588.46,1794528000,"11-13",0],[594.78,1794441600,"11-12",0],[611.38,1791849600,"10-13",1],[614.92,1791763200,"10-12",1]],"s":[[455.59,1797465600,"12-17",0],[410.12,1797379200,"12-16",0]],"fr":[],"fs":[]},"ANT":{"c":154.87,"r":[],"s":[[152.78,1798070400,"12-24",1],[136.64,1797984000,"12-23",0],[136.2,1797552000,"12-18",1],[130.07,1797465600,"12-17",0],[125.6,1797379200,"12-16",0],[116.31,1797206400,"12-14",0]],"fr":[],"fs":[]},"APT":{"c":0.3314,"r":[[0.3842,1796342400,"12-04",1],[0.3891,1796256000,"12-03",0],[0.4134,1795132800,"11-20",0],[0.4369,1795046400,"11-19",0],[0.4548,1794960000,"11-18",0],[0.5376,1794614400,"11-14",0]],"s":[],"fr":[[0.3392,1798329600,"12-18"],[0.3625,1797724800,"12-19"]],"fs":[]},"ARB":{"c":0.09894,"r":[[0.12257,1795132800,"11-20",1],[0.12432,1796342400,"12-04",0],[0.14588,1794614400,"11-14",0],[0.17595,1793232000,"10-29",1],[0.18568,1792713600,"10-23",1],[0.20063,1791331200,"10-07",1]],"s":[[0.08377,1788134400,"08-31",0],[0.07497,1787097600,"08-19",0]],"fr":[[0.09956,1798416000,"12-17"]],"fs":[]},"ASTER":{"c":0.3926,"r":[[0.4089,1796342400,"12-04",1],[0.4248,1797724800,"12-20",0],[0.4742,1796256000,"12-03",0],[0.4972,1795996800,"11-30",0],[0.5162,1795132800,"11-20",1],[0.5345,1795046400,"11-19",1]],"s":[],"fr":[],"fs":[]},"ATOM":{"c":0.904,"r":[[1.126,1796342400,"12-04",0],[1.169,1796256000,"12-03",0],[1.377,1794614400,"11-14",0],[1.538,1793836800,"11-05",0],[1.554,1793318400,"10-30",1],[1.653,1793232000,"10-29",0]],"s":[],"fr":[],"fs":[]},"AVAX":{"c":5.638,"r":[[6.335,1796342400,"12-04",0],[6.457,1796256000,"12-03",0],[7.036,1795132800,"11-20",1],[8.265,1794614400,"11-14",0],[8.855,1793836800,"11-05",1],[9.082,1793232000,"10-29",1]],"s":[],"fr":[[5.67,1798416000,"12-17"],[6.045,1797724800,"12-19"]],"fs":[]},"BCH":{"c":183.65,"r":[[209.71,1796342400,"12-04",0],[217.46,1796256000,"12-03",0],[222.31,1794614400,"11-14",0],[229.12,1794528000,"11-13",0],[240.49,1794268800,"11-10",0],[249.53,1794096000,"11-08",0]],"s":[[174.86,1797897600,"12-22",0],[157.38,1796515200,"12-06",0]],"fr":[],"fs":[]},"BEAT":{"c":0.04382,"r":[[0.05353,1798329600,"12-27",0],[0.05925,1796342400,"12-04",0],[0.06173,1796256000,"12-03",0],[0.08391,1795132800,"11-20",0],[0.08413,1794614400,"11-14",1],[0.10465,1794096000,"11-08",0]],"s":[],"fr":[],"fs":[]},"BIRB":{"c":0.08688,"r":[[0.10566,1780012800,"05-29",1],[0.10982,1779926400,"05-28",1],[0.11674,1779840000,"05-27",1],[0.12774,1779753600,"05-26",1],[0.13364,1779494400,"05-23",1],[0.1441,1779408000,"05-22",1]],"s":[],"fr":[],"fs":[[0.07406,1797552000,"11-14"]]},"BMT":{"c":0.01435,"r":[[0.01877,1795824000,"11-28",1],[0.01877,1798070400,"12-24",0],[0.02012,1795478400,"11-24",1],[0.02096,1795219200,"11-21",1],[0.02283,1795132800,"11-20",0],[0.0241,1794614400,"11-14",0]],"s":[],"fr":[],"fs":[]},"BNB":{"c":463.22,"r":[[527.06,1796342400,"12-04",0],[564.54,1796256000,"12-03",0],[583.07,1795132800,"11-20",1],[632.77,1794614400,"11-14",0],[658.83,1794528000,"11-13",0],[683.07,1794441600,"11-12",0]],"s":[[436.3,1797897600,"12-22",0],[429.13,1797465600,"12-17",1]],"fr":[],"fs":[]},"BTC":{"c":48996.6,"r":[[50403.9,1796860800,"12-10",1],[53615.3,1796342400,"12-04",0],[59618.1,1796256000,"12-03",0],[62615.4,1795132800,"11-20",1],[64056.0,1795046400,"11-19",1],[64976.3,1794960000,"11-18",0]],"s":[[46880.0,1798070400,"12-24",0],[44610.0,1797897600,"12-22",0],[43851.7,1797465600,"12-17",1],[42925.2,1796515200,"12-06",1]],"fr":[[49072.8,1798416000,"12-25"]],"fs":[]},"BTW":{"c":0.5011,"r":[[0.7466,1798329600,"12-27",0],[0.9126,1798243200,"12-26",0],[1.6328,1797897600,"12-22",0],[3.7919,1797638400,"12-19",0],[4.09,1797292800,"12-15",0]],"s":[[0.31304,1787097600,"08-19",1],[0.29288,1786838400,"08-16",1],[0.25517,1786665600,"08-14",0],[0.19782,1786579200,"08-13",0],[0.1854,1786492800,"08-12",0],[0.16691,1786060800,"08-07",1]],"fr":[[0.7735,1798243200,"12-23"],[0.936,1798070400,"11-27"]],"fs":[]},"BZ":{"c":88.18,"r":[[97.88,1794182400,"11-09",0],[105.07,1793750400,"11-04",0],[107.34,1793664000,"11-03",0],[112.01,1793577600,"11-02",0]],"s":[[78.93,1785974400,"08-06",0],[77.17,1783900800,"07-13",0],[72.1,1783382400,"07-07",0]],"fr":[],"fs":[]},"CL":{"c":80.19,"r":[[84.68,1796342400,"12-04",1],[87.63,1796256000,"12-03",0],[87.94,1794614400,"11-14",1],[88.22,1794441600,"11-12",1],[88.3,1794787200,"11-16",0],[91.19,1794182400,"11-09",0]],"s":[[74.7,1785974400,"08-06",0],[72.59,1783900800,"07-13",0],[68.67,1783382400,"07-07",0]],"fr":[[81.27,1798070400,"12-22"]],"fs":[]},"COIN":{"c":98.83,"r":[[111.25,1795132800,"11-20",1],[115.72,1795046400,"11-19",0],[118.45,1794960000,"11-18",0],[121.09,1794700800,"11-15",1],[126.8,1794614400,"11-14",0],[131.71,1794528000,"11-13",0]],"s":[[98.58,1798329600,"12-27",1],[94.18,1797638400,"12-19",1],[92.88,1797897600,"12-22",0]],"fr":[],"fs":[]},"CRCL":{"c":46.6,"r":[[50.6,1796256000,"12-03",1],[52.77,1795132800,"11-20",1],[56.76,1795046400,"11-19",0],[58.15,1794873600,"11-17",0],[61.78,1794614400,"11-14",0],[64.55,1794528000,"11-13",0]],"s":[],"fr":[],"fs":[]},"CRV":{"c":0.1311,"r":[[0.1641,1796342400,"12-04",0],[0.1755,1796256000,"12-03",0],[0.194,1795132800,"11-20",1],[0.2322,1794614400,"11-14",0],[0.2427,1794528000,"11-13",0],[0.2518,1794355200,"11-11",0]],"s":[[0.1276,1797552000,"12-18",1],[0.1269,1797897600,"12-22",1],[0.1218,1797465600,"12-17",0]],"fr":[],"fs":[]},"CRWV":{"c":57.84,"r":[[57.96,1794528000,"11-13",1],[58.08,1793577600,"11-02",1],[58.78,1793318400,"10-30",1],[62.11,1794355200,"11-11",0],[65.42,1793145600,"10-28",0],[65.51,1792540800,"10-21",0]],"s":[[50.95,1797984000,"12-23",0],[49.24,1797552000,"12-18",0],[46.91,1797465600,"12-17",0],[40.56,1797379200,"12-16",0],[39.39,1797206400,"12-14",0]],"fr":[],"fs":[[54.98,1797984000,"12-22"]]},"DASH":{"c":28.79,"r":[[32.8,1796342400,"12-04",0],[35.22,1796256000,"12-03",0],[36.7,1795132800,"11-20",1],[41.43,1794614400,"11-14",0],[42.49,1794528000,"11-13",0],[49.87,1793836800,"11-05",0]],"s":[[26.3,1797465600,"12-17",0],[22.12,1759276800,"10-01",0],[19.07,1751414400,"07-02",0]],"fr":[[29.78,1798329600,"12-25"]],"fs":[]},"DIA":{"c":0.148,"r":[[0.1588,1798243200,"12-26",1],[0.1854,1791763200,"10-12",1],[0.1857,1791417600,"10-08",1],[0.1862,1779408000,"05-22",1],[0.1862,1791676800,"10-11",1],[0.1887,1778889600,"05-16",1]],"s":[[0.1394,1798329600,"12-27",0],[0.1006,1797984000,"12-23",0],[0.0985,1797465600,"12-17",1],[0.0981,1797897600,"12-22",0]],"fr":[[0.1652,1798156800,"12-24"]],"fs":[[0.1359,1797984000,"11-08"],[0.1293,1797984000,"11-12"]]},"DOGE":{"c":0.04749,"r":[[0.05758,1796342400,"12-04",0],[0.05826,1796256000,"12-03",0],[0.06473,1794614400,"11-14",0],[0.06667,1794528000,"11-13",0],[0.06791,1794441600,"11-12",0],[0.07032,1794268800,"11-10",0]],"s":[[0.04388,1797465600,"12-17",0]],"fr":[[0.04958,1798243200,"12-25"]],"fs":[]},"DOT":{"c":0.5233,"r":[[0.6422,1796342400,"12-04",0],[0.6737,1796256000,"12-03",0],[0.6944,1795737600,"11-27",0],[0.7181,1795132800,"11-20",1],[0.8202,1794614400,"11-14",0],[0.8504,1794528000,"11-13",0]],"s":[],"fr":[[0.5299,1798329600,"12-17"],[0.5621,1797811200,"12-18"]],"fs":[]},"DRAM":{"c":40.11,"r":[[48.47,1793750400,"11-04",0],[50.42,1793577600,"11-02",0],[50.6,1793318400,"10-30",0],[53.56,1791936000,"10-14",1],[54.26,1793232000,"10-29",0],[54.37,1791849600,"10-13",1]],"s":[[37.21,1795824000,"11-28",0],[34.84,1795737600,"11-27",0]],"fr":[[41.18,1797897600,"12-17"]],"fs":[]},"EIGEN":{"c":0.06743,"r":[[0.07493,1798070400,"12-24",0],[0.07994,1797811200,"12-21",0],[0.09039,1797724800,"12-20",0],[0.0913,1796342400,"12-04",0],[0.1075,1796256000,"12-03",0],[0.1182,1795219200,"11-21",1]],"s":[[0.06402,1797465600,"12-17",0]],"fr":[],"fs":[]},"ENA":{"c":0.12398,"r":[[0.13498,1794614400,"11-14",1],[0.1426,1794528000,"11-13",0],[0.14742,1794441600,"11-12",0],[0.1569,1794355200,"11-11",0],[0.15886,1794096000,"11-08",0],[0.184,1793836800,"11-05",0]],"s":[[0.11978,1797638400,"12-19",1],[0.10154,1797465600,"12-17",0],[0.08766,1796688000,"12-08",0],[0.07919,1785628800,"08-02",1],[0.07602,1783641600,"07-10",0],[0.07092,1782950400,"07-02",0]],"fr":[],"fs":[]},"ETC":{"c":4.732,"r":[[5.412,1796342400,"12-04",0],[5.566,1796256000,"12-03",0],[5.832,1795910400,"11-29",1],[6.471,1794614400,"11-14",0],[6.679,1794528000,"11-13",0],[6.91,1794096000,"11-08",1]],"s":[[4.725,1797897600,"12-22",1]],"fr":[],"fs":[]},"ETH":{"c":1573.85,"r":[[1627.55,1796342400,"12-04",0],[1670.7,1796256000,"12-03",0],[1754.74,1795737600,"11-27",0],[1769.87,1795132800,"11-20",1],[1938.0,1794614400,"11-14",0],[2020.49,1794528000,"11-13",0]],"s":[[1445.1,1797897600,"12-22",0],[1414.28,1797552000,"12-18",0],[1355.11,1797465600,"12-17",0]],"fr":[],"fs":[]},"ETHFI":{"c":0.3358,"r":[[0.4431,1796342400,"12-04",0],[0.4729,1796256000,"12-03",0],[0.5726,1794614400,"11-14",0],[0.6906,1793232000,"10-29",0],[0.7171,1792627200,"10-22",0],[0.7441,1791763200,"10-12",0]],"s":[[0.3101,1781308800,"06-13",1]],"fr":[[0.3538,1798243200,"12-17"]],"fs":[]},"EWY":{"c":125.56,"r":[[140.87,1797292800,"12-15",0],[144.53,1797206400,"12-14",0],[157.91,1793318400,"10-30",1],[157.91,1793750400,"11-04",1],[158.5,1796342400,"12-04",0],[160.55,1793577600,"11-02",0]],"s":[],"fr":[],"fs":[]},"FARTCOIN":{"c":0.06823,"r":[[0.0824,1796342400,"12-04",0],[0.0847,1795132800,"11-20",1],[0.0855,1796256000,"12-03",0],[0.1075,1794614400,"11-14",0],[0.1146,1794441600,"11-12",0],[0.1183,1794096000,"11-08",1]],"s":[[0.05783,1797379200,"12-16",0]],"fr":[],"fs":[]},"FET":{"c":0.07549,"r":[[0.0804,1798329600,"12-27",0],[0.0913,1797724800,"12-20",0],[0.1211,1796342400,"12-04",0],[0.1244,1796256000,"12-03",0],[0.1491,1794614400,"11-14",0],[0.1645,1793836800,"11-05",0]],"s":[],"fr":[],"fs":[]},"FIGHT":{"c":0.01926,"r":[[0.037868,1797811200,"12-21",0]],"s":[[0.018996,1796515200,"12-06",1],[0.01868,1796601600,"12-07",1],[0.018481,1796256000,"12-03",1],[0.01773,1796342400,"12-04",1],[0.01648,1796428800,"12-05",0],[0.01238,1796083200,"12-01",0]],"fr":[[0.023727,1797984000,"12-09"],[0.025641,1797984000,"12-12"]],"fs":[]},"FIL":{"c":0.4211,"r":[[0.509,1796342400,"12-04",0],[0.5248,1796256000,"12-03",0],[0.5776,1795132800,"11-20",1],[0.6088,1794960000,"11-18",0],[0.6135,1794873600,"11-17",0],[0.711,1794614400,"11-14",0]],"s":[[0.4188,1797552000,"12-18",1]],"fr":[],"fs":[]},"FRAX":{"c":0.5252,"r":[[0.6145,1773878400,"03-19",0]],"s":[[0.3492,1798329600,"12-27",0],[0.3031,1798070400,"12-24",0],[0.2735,1797638400,"12-19",0],[0.2571,1797465600,"12-17",0],[0.1613,1797292800,"12-15",0],[0.1558,1796601600,"12-07",0]],"fr":[],"fs":[[0.5179,1798416000,"04-20"],[0.5083,1798416000,"04-27"]]},"GALA":{"c":0.000823,"r":[[0.000871,1798329600,"12-27",0],[0.000995,1798156800,"12-25",0],[0.001002,1797724800,"12-20",1],[0.001023,1797638400,"12-19",0],[0.001148,1797552000,"12-18",0],[0.001354,1796342400,"12-04",0]],"s":[[0.00081,1798070400,"12-24",1]],"fr":[[0.001043,1797552000,"12-17"]],"fs":[]},"GOOGL":{"c":290.65,"r":[[294.95,1796342400,"12-04",1],[297.63,1794787200,"11-16",1],[305.44,1794528000,"11-13",0],[326.59,1792713600,"10-23",1],[328.04,1793145600,"10-28",0],[334.38,1792627200,"10-22",0]],"s":[],"fr":[],"fs":[]},"HBAR":{"c":0.04542,"r":[[0.05449,1795132800,"11-20",1],[0.06168,1794614400,"11-14",0],[0.06455,1794528000,"11-13",0],[0.06718,1794096000,"11-08",1],[0.07354,1793836800,"11-05",0],[0.07579,1793232000,"10-29",0]],"s":[[0.04244,1730764800,"11-05",1]],"fr":[],"fs":[]},"HOME":{"c":0.01425,"r":[[0.01838,1784160000,"07-16",0],[0.02184,1782000000,"06-21",1],[0.02472,1781913600,"06-20",0],[0.02941,1781481600,"06-15",1],[0.03078,1781222400,"06-12",1],[0.03078,1781395200,"06-14",1]],"s":[[0.007304,1798070400,"12-24",1],[0.00724,1798329600,"12-27",0],[0.00668,1797984000,"12-23",0],[0.005524,1797897600,"12-22",0],[0.003016,1797552000,"12-18",1],[0.003003,1797811200,"12-21",0]],"fr":[],"fs":[[0.0101,1798416000,"07-17"],[0.009266,1798416000,"12-26"]]},"HYPE":{"c":68.969,"r":[[71.924,1794614400,"11-14",1],[72.799,1794441600,"11-12",1],[75.355,1794268800,"11-10",0],[76.745,1794182400,"11-09",0],[78.135,1794096000,"11-08",0],[84.891,1793836800,"11-05",0]],"s":[[63.38,1797897600,"12-22",0],[59.112,1797292800,"12-15",0],[58.338,1796774400,"12-09",1],[57.052,1786924800,"08-17",1],[56.023,1786579200,"08-13",1],[47.063,1779235200,"05-20",0]],"fr":[],"fs":[]},"ICP":{"c":1.407,"r":[[1.887,1796342400,"12-04",0],[1.979,1796256000,"12-03",0],[2.197,1795132800,"11-20",0],[2.321,1794960000,"11-18",0],[2.507,1794614400,"11-14",1],[2.507,1794873600,"11-17",0]],"s":[[1.356,1797465600,"12-17",1]],"fr":[],"fs":[]},"INIT":{"c":0.16743,"r":[[0.3278,1760054400,"10-10",1],[0.3634,1758499200,"09-22",1],[0.4062,1755475200,"08-18",1],[0.4323,1755216000,"08-15",1],[0.4848,1755129600,"08-14",0],[0.5334,1753315200,"07-24",0]],"s":[[0.15233,1797379200,"12-16",1],[0.15002,1797984000,"12-23",1],[0.08244,1795651200,"11-26",1],[0.07345,1789948800,"09-21",0],[0.06789,1789603200,"09-17",0],[0.0633,1788998400,"09-10",1]],"fr":[[0.21486,1797811200,"12-19"],[0.22706,1797811200,"12-18"]],"fs":[]},"INJ":{"c":4.997,"r":[[6.343,1795478400,"11-24",1],[6.375,1796342400,"12-04",0],[6.383,1795219200,"11-21",1],[6.47,1796256000,"12-03",0],[7.121,1795132800,"11-20",0],[8.246,1794614400,"11-14",0]],"s":[[4.745,1797897600,"12-22",0],[4.539,1787184000,"08-20",1],[4.055,1787097600,"08-19",0],[3.797,1778198400,"05-08",0],[3.663,1777939200,"05-05",0],[3.632,1777680000,"05-02",0]],"fr":[],"fs":[]},"INTC":{"c":58.54,"r":[[62.97,1793664000,"11-03",1],[63.91,1796342400,"12-04",0],[67.08,1793577600,"11-02",0],[71.86,1793318400,"10-30",0],[94.04,1793232000,"10-29",0],[95.95,1792540800,"10-21",1]],"s":[[53.67,1797465600,"12-17",0],[49.9,1775433600,"04-06",1],[49.6,1775520000,"04-07",1],[45.8,1775088000,"04-02",0],[43.72,1775001600,"04-01",0]],"fr":[],"fs":[]},"JUP":{"c":0.1915,"r":[[0.2417,1796256000,"12-03",1],[0.2429,1796342400,"12-04",0],[0.2516,1795132800,"11-20",1],[0.2664,1794614400,"11-14",1],[0.2703,1794528000,"11-13",1],[0.2864,1793232000,"10-29",0]],"s":[[0.1788,1787184000,"08-20",1],[0.1661,1781308800,"06-13",1],[0.1656,1787097600,"08-19",0],[0.1593,1781222400,"06-12",0],[0.1469,1781136000,"06-11",0],[0.1367,1770940800,"02-13",0]],"fr":[],"fs":[]},"KORU":{"c":6.153,"r":[[9.379,1796342400,"12-04",0],[10.39,1793836800,"11-05",0],[11.63,1793750400,"11-04",0],[11.78,1793318400,"10-30",1],[12.16,1793577600,"11-02",0],[13.68,1793232000,"10-29",0]],"s":[[5.177,1795737600,"11-27",0]],"fr":[],"fs":[]},"LDO":{"c":0.2167,"r":[[0.2286,1797724800,"12-20",0],[0.2382,1796256000,"12-03",0],[0.2406,1795219200,"11-21",1],[0.2607,1795132800,"11-20",0],[0.3048,1794614400,"11-14",0],[0.3125,1794528000,"11-13",0]],"s":[[0.2029,1797552000,"12-18",1],[0.1842,1797465600,"12-17",0]],"fr":[],"fs":[]},"LINK":{"c":7.584,"r":[[8.738,1796342400,"12-04",0],[8.938,1796256000,"12-03",0],[9.896,1794614400,"11-14",0],[10.243,1794528000,"11-13",0],[10.253,1794441600,"11-12",0],[10.686,1794268800,"11-10",0]],"s":[[7.47,1797897600,"12-22",1],[7.45,1797552000,"12-18",1],[6.922,1797465600,"12-17",0]],"fr":[],"fs":[]},"LIT":{"c":2.5357,"r":[[2.7198,1796256000,"12-03",1],[3.0314,1794787200,"11-16",1],[3.2925,1794614400,"11-14",0],[3.2982,1794441600,"11-12",1],[3.5497,1792713600,"10-23",1],[3.9163,1792627200,"10-22",0]],"s":[[2.3107,1797465600,"12-17",1],[1.7781,1782777600,"06-30",1],[1.73,1782864000,"07-01",0],[1.5833,1782432000,"06-26",0],[1.2936,1780185600,"05-31",1],[1.2753,1780358400,"06-02",0]],"fr":[],"fs":[]},"LTC":{"c":39.81,"r":[[49.61,1794614400,"11-14",0],[50.39,1794528000,"11-13",0],[52.32,1794096000,"11-08",0],[56.47,1793318400,"10-30",1],[56.47,1793836800,"11-05",0],[57.06,1793750400,"11-04",0]],"s":[[39.43,1797120000,"12-13",1],[35.87,1796947200,"12-11",0]],"fr":[[39.83,1798416000,"12-16"],[40.04,1798416000,"12-18"]],"fs":[]},"META":{"c":728.3,"r":[[736.92,1797897600,"12-22",1],[744.29,1792108800,"10-16",1],[744.76,1792022400,"10-15",1],[770.69,1791936000,"10-14",0],[781.35,1790294400,"09-25",0]],"s":[[724.11,1797984000,"12-23",1],[713.6,1797811200,"12-21",0],[698.84,1797552000,"12-18",0],[677.89,1797465600,"12-17",0],[640.55,1796774400,"12-09",1],[637.3,1796947200,"12-11",0]],"fr":[[728.5,1798416000,"12-24"],[731.79,1798243200,"12-25"]],"fs":[[716.73,1797811200,"10-22"],[714.06,1797552000,"10-18"]]},"MINIMAX":{"c":29.7,"r":[[35.51,1790553600,"09-28",0],[37.53,1790121600,"09-23",0],[40.54,1790035200,"09-22",0],[40.88,1789948800,"09-21",0],[41.09,1788998400,"09-10",0],[46.16,1788825600,"09-08",0]],"s":[[28.59,1797811200,"12-21",1],[27.04,1797984000,"12-23",0],[26.31,1797465600,"12-17",0],[23.02,1796860800,"12-10",1],[22.55,1796947200,"12-11",0],[19.51,1796428800,"12-05",0]],"fr":[[31.79,1798416000,"12-27"],[31.86,1798416000,"12-24"]],"fs":[]},"MON":{"c":0.009172,"r":[[0.00931,1796256000,"12-03",1],[0.01386,1795478400,"11-24",0],[0.01442,1795132800,"11-20",0],[0.01703,1794614400,"11-14",0],[0.01745,1794528000,"11-13",0],[0.01842,1793836800,"11-05",0]],"s":[[0.007316,1797897600,"12-22",0]],"fr":[],"fs":[]},"MRVL":{"c":161.95,"r":[[174.62,1797897600,"12-22",0],[175.83,1793750400,"11-04",1],[180.93,1793664000,"11-03",0],[206.32,1793577600,"11-02",0],[211.41,1793318400,"10-30",0],[235.4,1793232000,"10-29",0]],"s":[[140.54,1796169600,"12-02",1],[139.93,1795910400,"11-29",1],[125.59,1795392000,"11-23",1]],"fr":[[169.06,1797897600,"12-18"]],"fs":[]},"MSTR":{"c":64.32,"r":[[73.55,1796342400,"12-04",0],[84.65,1796256000,"12-03",0],[88.05,1795132800,"11-20",1],[95.15,1795046400,"11-19",0],[100.58,1794960000,"11-18",0],[110.33,1794614400,"11-14",0]],"s":[[61.07,1798070400,"12-24",0],[57.21,1797897600,"12-22",0],[54.97,1797552000,"12-18",0],[54.01,1797465600,"12-17",0]],"fr":[],"fs":[[57.36,1797552000,"12-16"]]},"MU":{"c":745.75,"r":[[800.03,1797897600,"12-22",0],[820.36,1797552000,"12-18",1],[874.52,1793750400,"11-04",0],[915.82,1793318400,"10-30",1],[916.15,1793577600,"11-02",0],[967.82,1791936000,"10-14",1]],"s":[[737.21,1797379200,"12-16",1],[696.34,1796947200,"12-11",0],[648.16,1796774400,"12-09",0],[644.87,1795910400,"11-29",0],[578.33,1777939200,"05-05",1],[539.75,1777852800,"05-04",0]],"fr":[],"fs":[]},"NATGAS":{"c":2.773,"r":[[3.087,1798329600,"12-27",0],[3.196,1798070400,"12-24",0],[3.38,1797465600,"12-17",0],[3.706,1796256000,"12-03",1],[3.736,1795564800,"11-25",0]],"s":[[2.73,1787011200,"08-18",1],[2.594,1777507200,"04-30",0]],"fr":[[2.776,1798416000,"08-21"]],"fs":[]},"NBIS":{"c":93.88,"r":[[100.28,1797897600,"12-22",0],[115.35,1795046400,"11-19",1],[117.85,1796342400,"12-04",0],[118.22,1794960000,"11-18",0],[119.67,1794873600,"11-17",0],[131.79,1794528000,"11-13",0]],"s":[[92.95,1797465600,"12-17",1],[84.3,1795392000,"11-23",1]],"fr":[],"fs":[]},"NEAR":{"c":2.207,"r":[[2.565,1797206400,"12-14",0],[2.968,1796428800,"12-05",1],[3.532,1796342400,"12-04",0],[3.559,1796256000,"12-03",0],[3.64,1794528000,"11-13",0],[3.745,1794096000,"11-08",1]],"s":[[2.17,1788652800,"09-06",1],[1.805,1788134400,"08-31",0],[1.758,1787270400,"08-21",1],[1.58,1779148800,"05-19",1],[1.579,1779235200,"05-20",1],[1.562,1787097600,"08-19",0]],"fr":[],"fs":[]},"NEO":{"c":1.403,"r":[[1.49,1796342400,"12-04",0],[1.536,1796256000,"12-03",0],[1.591,1795132800,"11-20",1],[1.716,1794614400,"11-14",0],[1.87,1794096000,"11-08",1],[2.011,1793836800,"11-05",0]],"s":[[1.222,1796515200,"12-06",0]],"fr":[],"fs":[[1.366,1797897600,"12-21"]]},"NVDA":{"c":142.13,"r":[[151.34,1796342400,"12-04",0],[153.28,1796256000,"12-03",0],[157.34,1796169600,"12-02",0],[157.37,1795737600,"11-27",1],[166.79,1794700800,"11-15",1],[166.95,1794787200,"11-16",1]],"s":[[133.12,1797552000,"12-18",1],[124.07,1797465600,"12-17",0]],"fr":[],"fs":[]},"O":{"c":0.1574,"r":[[0.2429,1797984000,"12-23",0],[0.3503,1797897600,"12-22",0],[0.4548,1797811200,"12-21",0],[0.5753,1797724800,"12-20",0],[0.787,1797638400,"12-19",0],[1.226,1797552000,"12-18",0]],"s":[],"fr":[[0.394,1797811200,"11-04"],[0.4161,1797811200,"11-09"]],"fs":[]},"ONDO":{"c":0.1498,"r":[[0.1655,1797897600,"12-22",1],[0.1924,1797811200,"12-21",0],[0.2237,1797724800,"12-20",0],[0.2717,1796342400,"12-04",0],[0.2809,1796256000,"12-03",0],[0.2995,1795132800,"11-20",1]],"s":[],"fr":[[0.1982,1797724800,"12-17"]],"fs":[]},"OP":{"c":0.06105,"r":[[0.07417,1796342400,"12-04",0],[0.07515,1796256000,"12-03",0],[0.07531,1795132800,"11-20",1],[0.09294,1794614400,"11-14",0],[0.09698,1794528000,"11-13",0],[0.10243,1794096000,"11-08",1]],"s":[],"fr":[[0.06356,1798329600,"12-24"]],"fs":[]},"PAXG":{"c":3582.04,"r":[[3687.24,1797379200,"12-16",1],[3839.9,1794960000,"11-18",0],[3916.5,1794528000,"11-13",0],[3994.33,1794441600,"11-12",0],[4125.99,1794268800,"11-10",0],[4127.07,1792627200,"10-22",1]],"s":[[3550.22,1795737600,"11-27",0],[3525.93,1756944000,"09-04",1],[3525.12,1795305600,"11-22",1],[3485.0,1756771200,"09-02",1],[3456.0,1756598400,"08-31",1],[3449.77,1756684800,"09-01",1]],"fr":[],"fs":[]},"PENGU":{"c":0.003168,"r":[[0.004118,1796342400,"12-04",0],[0.004494,1796256000,"12-03",0],[0.004624,1795132800,"11-20",1],[0.005082,1794873600,"11-17",0],[0.006115,1794614400,"11-14",0],[0.006442,1794096000,"11-08",1]],"s":[[0.003139,1797465600,"12-17",1]],"fr":[],"fs":[]},"POL":{"c":0.05583,"r":[[0.05812,1797897600,"12-22",1],[0.05868,1797811200,"12-21",0],[0.0624,1797206400,"12-14",0],[0.06931,1796342400,"12-04",0],[0.07483,1796256000,"12-03",0],[0.07994,1795132800,"11-20",1]],"s":[],"fr":[[0.05632,1798243200,"12-25"]],"fs":[]},"PUMP":{"c":0.003494,"r":[[0.003957,1794009600,"11-07",0],[0.004384,1793836800,"11-05",0],[0.004652,1793232000,"10-29",0],[0.004698,1792713600,"10-23",0],[0.005137,1791936000,"10-14",1],[0.005144,1791849600,"10-13",1]],"s":[[0.003087,1798329600,"12-27",1],[0.003044,1798156800,"12-25",1],[0.002743,1798070400,"12-24",0],[0.002522,1797552000,"12-18",1],[0.002101,1785801600,"08-04",1],[0.002078,1785628800,"08-02",1]],"fr":[],"fs":[[0.003484,1798416000,"11-14"]]},"QQQ":{"c":679.68,"r":[[684.78,1794787200,"11-16",0],[694.31,1794528000,"11-13",0],[701.03,1793577600,"11-02",1],[702.62,1793750400,"11-04",0],[706.72,1793318400,"10-30",0],[721.39,1793232000,"10-29",0]],"s":[[660.64,1797552000,"12-18",0],[639.6,1797465600,"12-17",0],[623.13,1795392000,"11-23",1],[620.29,1795305600,"11-22",1],[608.95,1795564800,"11-25",0]],"fr":[],"fs":[]},"RENDER":{"c":0.996,"r":[[1.248,1796342400,"12-04",0],[1.289,1796256000,"12-03",0],[1.39,1795132800,"11-20",1],[1.545,1794614400,"11-14",0],[1.561,1794441600,"11-12",0],[1.719,1793232000,"10-29",0]],"s":[],"fr":[],"fs":[]},"RIVER":{"c":1.4101,"r":[[1.423,1788220800,"09-01",1],[1.429,1789257600,"09-13",1],[1.498,1788134400,"08-31",1],[1.535,1789171200,"09-12",0],[1.706,1788048000,"08-30",0],[1.856,1787875200,"08-28",0]],"s":[[1.189,1798329600,"12-27",0],[0.9811,1797552000,"12-18",0]],"fr":[],"fs":[[1.295,1798329600,"09-23"],[1.208,1797984000,"10-13"]]},"RUNE":{"c":0.4862,"r":[[0.5321,1796342400,"12-04",0],[0.5713,1796256000,"12-03",0],[0.6497,1793491200,"11-01",1],[0.6536,1793750400,"11-04",1],[0.6741,1793836800,"11-05",0],[0.7076,1791763200,"10-12",1]],"s":[[0.4004,1783987200,"07-14",1],[0.3926,1787097600,"08-19",1],[0.378,1781136000,"06-11",1],[0.3391,1780963200,"06-09",0]],"fr":[],"fs":[]},"SAMSUNG":{"c":133.88,"r":[[145.95,1796860800,"12-10",0],[160.71,1796342400,"12-04",0],[161.66,1794528000,"11-13",0],[169.58,1793750400,"11-04",0],[171.08,1793318400,"10-30",1],[173.01,1793577600,"11-02",0]],"s":[],"fr":[],"fs":[]},"SEI":{"c":0.0292,"r":[[0.03049,1798329600,"12-27",0],[0.03449,1796342400,"12-04",0],[0.03599,1796256000,"12-03",0],[0.03971,1795737600,"11-27",0],[0.04285,1794614400,"11-14",0],[0.04571,1794096000,"11-08",0]],"s":[[0.0284,1797465600,"12-17",1],[0.02647,1796428800,"12-05",0]],"fr":[],"fs":[]},"SKHY":{"c":121.94,"r":[[146.03,1796342400,"12-04",0],[154.98,1793750400,"11-04",0],[155.16,1793318400,"10-30",1],[158.32,1793577600,"11-02",0],[162.03,1791849600,"10-13",1],[166.43,1793232000,"10-29",0]],"s":[[115.33,1797379200,"12-16",0],[108.57,1795392000,"11-23",1]],"fr":[],"fs":[]},"SKHYNIX":{"c":864.84,"r":[[1090.14,1796342400,"12-04",0],[1098.89,1793750400,"11-04",0],[1115.35,1793577600,"11-02",0],[1167.2,1791849600,"10-13",1],[1184.63,1793232000,"10-29",0],[1236.34,1791763200,"10-12",0]],"s":[[820.62,1797379200,"12-16",0],[778.05,1795392000,"11-23",1]],"fr":[],"fs":[]},"SKYAI":{"c":0.05652,"r":[[0.25805,1782604800,"06-28",0],[0.48563,1778716800,"05-14",0],[0.61459,1778630400,"05-13",0]],"s":[[0.04571,1797206400,"12-14",1],[0.04346,1796947200,"12-11",1],[0.04212,1797897600,"12-22",0],[0.03651,1796860800,"12-10",1],[0.036,1796688000,"12-08",1],[0.01708,1762992000,"11-13",1]],"fr":[[0.08346,1798416000,"12-26"]],"fs":[]},"SNDK":{"c":87.77,"r":[[120.9675,1794528000,"11-13",0],[122.37375,1794441600,"11-12",0],[128.885,1793836800,"11-05",0],[143.62125,1793750400,"11-04",0],[149.91,1793577600,"11-02",0],[165.21375,1793318400,"10-30",0]],"s":[[80.37,1797379200,"12-16",0]],"fr":[],"fs":[]},"SNXX":{"c":14.94,"r":[[18.49,1790208000,"09-24",1],[18.72,1796860800,"12-10",1]],"s":[[12.84,1797379200,"12-16",0],[2.018,1796688000,"12-08",0],[1.998,1796256000,"12-03",1]],"fr":[],"fs":[]},"SOL":{"c":60.09,"r":[[69.87,1796342400,"12-04",0],[71.49,1796256000,"12-03",0],[73.54,1795132800,"11-20",1],[78.46,1794614400,"11-14",1],[82.38,1794528000,"11-13",0],[83.9,1794441600,"11-12",0]],"s":[[58.78,1798070400,"12-24",1],[56.45,1797897600,"12-22",0],[53.99,1797465600,"12-17",0]],"fr":[],"fs":[]},"SOXL":{"c":39.54,"r":[[43.94,1797897600,"12-22",0],[49.91,1796342400,"12-04",0],[54.9,1794960000,"11-18",1],[56.08,1794873600,"11-17",1],[56.47,1795046400,"11-19",0],[59.19,1794787200,"11-16",0]],"s":[[36.11,1797465600,"12-17",1],[29.19,1797379200,"12-16",0]],"fr":[],"fs":[]},"SOXS":{"c":36.08,"r":[[43.89,1797465600,"12-17",0],[56.31,1797379200,"12-16",0],[57.24,1796774400,"12-09",1],[61.85,1795651200,"11-26",1],[77.49,1795392000,"11-23",0],[78.49,1794182400,"11-09",1]],"s":[[33.5,1797897600,"12-22",0],[30.15,1791417600,"10-08",0],[28.63,1791158400,"10-05",0]],"fr":[],"fs":[]},"SPCX":{"c":154.89,"r":[[158.29,1792627200,"10-22",1],[163.9,1791849600,"10-13",1],[167.25,1791763200,"10-12",0],[168.65,1791417600,"10-08",0],[171.36,1791331200,"10-07",0],[176.95,1782864000,"07-01",0]],"s":[[154.77,1798070400,"12-24",1],[150.4,1797984000,"12-23",0],[146.04,1797465600,"12-17",0],[145.22,1797292800,"12-15",1],[135.18,1796947200,"12-11",0],[130.86,1796774400,"12-09",0]],"fr":[],"fs":[]},"SPY":{"c":739.52,"r":[[740.95,1796342400,"12-04",1],[741.7,1795046400,"11-19",1],[742.79,1794873600,"11-17",0],[757.04,1794787200,"11-16",0],[763.78,1794528000,"11-13",0],[769.81,1793836800,"11-05",0]],"s":[[728.81,1797638400,"12-19",1],[713.9,1797552000,"12-18",0],[697.21,1797465600,"12-17",0]],"fr":[],"fs":[]},"STRK":{"c":0.05443,"r":[[0.0667,1798156800,"12-25",1],[0.07475,1792195200,"10-17",0],[0.08657,1791936000,"10-14",1],[0.08859,1792108800,"10-16",0],[0.12466,1791763200,"10-12",0],[0.1361,1764460800,"11-30",0]],"s":[[0.05343,1798070400,"12-24",1],[0.04385,1797724800,"12-20",0],[0.03194,1796428800,"12-05",0],[0.02402,1787184000,"08-20",0],[0.02237,1787097600,"08-19",0]],"fr":[],"fs":[[0.04507,1797724800,"12-16"]]},"STX":{"c":0.1754,"r":[[0.2453,1796342400,"12-04",0],[0.2621,1796256000,"12-03",0],[0.2869,1794614400,"11-14",0],[0.3121,1794441600,"11-12",0],[0.3703,1792627200,"10-22",0],[0.3781,1792281600,"10-18",1]],"s":[[0.1738,1797552000,"12-18",1],[0.1678,1797465600,"12-17",1],[0.1449,1787270400,"08-21",0],[0.1282,1787184000,"08-20",0]],"fr":[],"fs":[]},"SUI":{"c":0.5558,"r":[[0.6646,1796342400,"12-04",0],[0.6679,1796256000,"12-03",0],[0.7162,1795132800,"11-20",1],[0.799,1794614400,"11-14",0],[0.8286,1794528000,"11-13",0],[0.859,1794096000,"11-08",1]],"s":[[0.5557,1797552000,"12-18",1],[0.5233,1797465600,"12-17",0]],"fr":[[0.59,1797724800,"12-19"]],"fs":[]},"TAO":{"c":177.22,"r":[[193.23,1795132800,"11-20",1],[216.83,1794614400,"11-14",0],[217.77,1794441600,"11-12",1],[238.21,1793836800,"11-05",0],[239.88,1793318400,"10-30",1],[260.32,1793232000,"10-29",0]],"s":[[170.6,1798243200,"12-26",0],[165.6,1798070400,"12-24",0],[163.97,1797638400,"12-19",1],[155.16,1797552000,"12-18",0],[150.07,1797465600,"12-17",0]],"fr":[],"fs":[[160.17,1797552000,"12-14"]]},"TIA":{"c":0.237,"r":[[0.3095,1796342400,"12-04",0],[0.3339,1796256000,"12-03",0],[0.3849,1794614400,"11-14",0],[0.4451,1794528000,"11-13",0],[0.4684,1793836800,"11-05",0],[0.491,1793318400,"10-30",1]],"s":[],"fr":[],"fs":[]},"TQQQ":{"c":54.08,"r":[[54.93,1794873600,"11-17",1],[56.27,1795046400,"11-19",0],[58.91,1794787200,"11-16",0],[61.27,1794528000,"11-13",0],[61.84,1794355200,"11-11",0],[62.37,1793836800,"11-05",0]],"s":[[49.71,1797552000,"12-18",0],[45.47,1797465600,"12-17",0]],"fr":[],"fs":[]},"TRUMP":{"c":0.7668,"r":[[0.843,1796342400,"12-04",1],[0.845,1796169600,"12-02",1],[0.888,1795824000,"11-28",1],[0.958,1795132800,"11-20",1],[1.101,1794614400,"11-14",1],[1.121,1794528000,"11-13",0]],"s":[[0.719,1797206400,"12-14",1],[0.684,1795996800,"11-30",1]],"fr":[],"fs":[]},"TRX":{"c":0.28444,"r":[[0.29184,1796256000,"12-03",0],[0.29268,1796083200,"12-01",1],[0.29877,1795996800,"11-30",0],[0.31076,1795132800,"11-20",1],[0.31385,1794614400,"11-14",1],[0.31559,1794528000,"11-13",0]],"s":[[0.2844,1798070400,"12-24",1],[0.27664,1797897600,"12-22",0],[0.26746,1796774400,"12-09",1],[0.25468,1796515200,"12-06",0],[0.25404,1746748800,"05-09",1],[0.24806,1746662400,"05-08",0]],"fr":[],"fs":[]},"TSLA":{"c":385.48,"r":[[394.63,1797897600,"12-22",1],[415.97,1796601600,"12-07",0],[424.25,1780358400,"06-02",1],[424.38,1780617600,"06-05",1],[433.62,1780444800,"06-03",1],[437.91,1782950400,"07-02",0]],"s":[[373.08,1797552000,"12-18",0],[364.91,1797465600,"12-17",0],[351.35,1797206400,"12-14",0],[338.59,1793923200,"11-06",0],[335.7,1786665600,"08-14",1],[326.73,1786320000,"08-10",1]],"fr":[],"fs":[[374.68,1797552000,"12-16"]]},"UNI":{"c":4.636,"r":[[4.845,1796256000,"12-03",0],[4.978,1795132800,"11-20",1],[5.786,1794614400,"11-14",0],[6.098,1794528000,"11-13",0],[6.267,1794441600,"11-12",0],[6.822,1794355200,"11-11",0]],"s":[[4.158,1797897600,"12-22",0],[3.952,1797552000,"12-18",0],[3.835,1797465600,"12-17",0],[3.266,1787097600,"08-19",0],[3.15,1783036800,"07-03",1],[3.066,1783296000,"07-06",0]],"fr":[],"fs":[[4.602,1798416000,"12-04"]]},"USAR":{"c":6.982,"r":[[6.995,1797984000,"12-23",1],[8.096,1796342400,"12-04",0],[9.05,1793750400,"11-04",1],[9.92,1793577600,"11-02",0],[10.28,1793318400,"10-30",0],[11.37,1792022400,"10-15",1]],"s":[[6.317,1798156800,"12-25",1],[5.174,1798070400,"12-24",0]],"fr":[],"fs":[[6.593,1798416000,"12-14"],[6.501,1798416000,"12-27"]]},"VET":{"c":0.00408,"r":[[0.004659,1796256000,"12-03",1],[0.004722,1795910400,"11-29",1],[0.004805,1797811200,"12-21",0],[0.005091,1794614400,"11-14",1],[0.005125,1797724800,"12-20",0],[0.005235,1794528000,"11-13",0]],"s":[[0.004001,1797638400,"12-19",1]],"fr":[[0.004204,1798329600,"12-24"]],"fs":[]},"VIRTUAL":{"c":0.3101,"r":[[0.339,1796342400,"12-04",1],[0.3637,1796256000,"12-03",0],[0.3833,1795219200,"11-21",1],[0.4196,1795132800,"11-20",0],[0.5146,1794614400,"11-14",0],[0.5323,1794441600,"11-12",0]],"s":[[0.3052,1798070400,"12-24",1],[0.2865,1797984000,"12-23",0],[0.2671,1797552000,"12-18",0],[0.2528,1797465600,"12-17",0]],"fr":[],"fs":[]},"VVV":{"c":36.766,"r":[],"s":[[31.878,1798070400,"12-24",1],[28.52,1797724800,"12-20",1],[28.49,1797984000,"12-23",0],[28.218,1797897600,"12-22",0],[27.672,1797638400,"12-19",0],[25.654,1797552000,"12-18",0]],"fr":[],"fs":[[33.588,1798416000,"09-23"]]},"WIF":{"c":0.1094,"r":[[0.1201,1796774400,"12-09",1],[0.14,1796256000,"12-03",1],[0.1408,1796342400,"12-04",0],[0.1493,1794614400,"11-14",0],[0.153,1794528000,"11-13",0],[0.1623,1794096000,"11-08",0]],"s":[[0.1026,1797465600,"12-17",0]],"fr":[[0.1115,1798329600,"12-24"]],"fs":[]},"WLD":{"c":0.2465,"r":[[0.2682,1797897600,"12-22",1],[0.2964,1794614400,"11-14",0],[0.3354,1794096000,"11-08",0],[0.3823,1793836800,"11-05",0],[0.402,1793750400,"11-04",0],[0.4184,1793318400,"10-30",0]],"s":[[0.2344,1797638400,"12-19",1],[0.2185,1797552000,"12-18",0],[0.1898,1797465600,"12-17",0]],"fr":[],"fs":[[0.2386,1797638400,"12-04"]]},"WLFI":{"c":0.006356,"r":[[0.00774,1796860800,"12-10",0],[0.00854,1796428800,"12-05",0],[0.01166,1796342400,"12-04",0],[0.01317,1796256000,"12-03",0],[0.01527,1796169600,"12-02",0],[0.01543,1795996800,"11-30",1]],"s":[[0.006156,1797465600,"12-17",1]],"fr":[],"fs":[]},"WOO":{"c":0.00928,"r":[[0.01289,1797638400,"12-19",0],[0.01328,1797465600,"12-17",0],[0.01368,1791331200,"10-07",1],[0.01411,1790726400,"09-30",1],[0.01413,1790899200,"10-02",1],[0.01442,1790553600,"09-28",1]],"s":[],"fr":[[0.01182,1797638400,"12-13"]],"fs":[[0.00917,1798070400,"12-20"],[0.00898,1797984000,"12-22"]]},"XAG":{"c":42.15,"r":[[44.31,1797206400,"12-14",0],[47.57,1794960000,"11-18",0],[49.11,1794700800,"11-15",0],[50.89,1794528000,"11-13",0],[52.06,1794441600,"11-12",0],[53.56,1793836800,"11-05",1]],"s":[[41.41,1795737600,"11-27",1],[40.95,1795651200,"11-26",1]],"fr":[],"fs":[]},"XAU":{"c":3609.38,"r":[[3752.46,1797206400,"12-14",0],[3844.0,1796860800,"12-10",0],[3855.25,1794960000,"11-18",1],[3929.1,1794528000,"11-13",0],[4007.37,1794441600,"11-12",0],[4073.86,1794355200,"11-11",0]],"s":[[3576.81,1796169600,"12-02",1],[3565.0,1795737600,"11-27",0]],"fr":[[3659.0,1797811200,"12-17"]],"fs":[]},"XAUT":{"c":3589.79,"r":[[3820.88,1796860800,"12-10",0],[3836.38,1794960000,"11-18",0],[3913.98,1794528000,"11-13",0],[3992.95,1794441600,"11-12",0],[4123.33,1794268800,"11-10",0],[4123.67,1792627200,"10-22",1]],"s":[[3553.4,1795737600,"11-27",0],[3547.92,1795651200,"11-26",0]],"fr":[[3628.86,1797811200,"12-03"]],"fs":[]},"XLM":{"c":0.11162,"r":[[0.13483,1795132800,"11-20",1],[0.14669,1794614400,"11-14",0],[0.14969,1794268800,"11-10",1],[0.15065,1794528000,"11-13",0],[0.1518,1794096000,"11-08",1],[0.16919,1793836800,"11-05",0]],"s":[[0.10035,1796428800,"12-05",0],[0.0934,1730851200,"11-06",0],[0.0898,1728604800,"10-11",1],[0.08971,1728864000,"10-14",1],[0.08748,1725667200,"09-07",0]],"fr":[],"fs":[]},"XMR":{"c":392.23,"r":[[421.53,1795996800,"11-30",0],[476.19,1795737600,"11-27",0],[529.55,1795651200,"11-26",0],[535.57,1794614400,"11-14",0],[553.0,1794528000,"11-13",0],[584.3,1794441600,"11-12",0]],"s":[[379.33,1798156800,"12-25",1],[367.05,1798070400,"12-24",0],[355.53,1797638400,"12-19",1],[333.83,1797120000,"12-13",0],[315.71,1796688000,"12-08",0],[233.42,1745798400,"04-28",1]],"fr":[],"fs":[[363.44,1797638400,"12-04"]]},"XPD":{"c":936.35,"r":[[981.99,1796342400,"12-04",1],[991.54,1796601600,"12-07",0],[1008.68,1794787200,"11-16",0],[1043.24,1794441600,"11-12",0],[1052.01,1793059200,"10-27",1],[1065.72,1792713600,"10-23",1]],"s":[[921.69,1798070400,"12-24",0],[881.22,1796947200,"12-11",1]],"fr":[],"fs":[]},"XPL":{"c":0.0236,"r":[[0.03018,1796428800,"12-05",0],[0.04696,1796342400,"12-04",0],[0.0504,1794614400,"11-14",0],[0.05723,1794096000,"11-08",0],[0.06584,1793836800,"11-05",0],[0.06719,1793750400,"11-04",0]],"s":[],"fr":[[0.02525,1798243200,"12-25"]],"fs":[]},"XPT":{"c":1383.88,"r":[[1398.56,1795046400,"11-19",1],[1401.07,1798070400,"12-24",1],[1407.85,1796774400,"12-09",0],[1441.28,1794960000,"11-18",0],[1584.85,1792713600,"10-23",1],[1625.39,1792627200,"10-22",0]],"s":[],"fr":[],"fs":[]},"XRP":{"c":0.7727,"r":[[0.8727,1796342400,"12-04",0],[0.9343,1796256000,"12-03",0],[0.9726,1795132800,"11-20",1],[1.0133,1794614400,"11-14",1],[1.0438,1794528000,"11-13",0],[1.0608,1794441600,"11-12",0]],"s":[[0.7716,1798070400,"12-24",1],[0.7349,1797897600,"12-22",0],[0.7285,1797465600,"12-17",0],[0.5139,1730851200,"11-06",0],[0.4734,1720828800,"07-13",1]],"fr":[],"fs":[]},"ZEC":{"c":817.72,"r":[[834.99,1796601600,"12-07",1],[928.39,1796428800,"12-05",0],[991.97,1794528000,"11-13",0],[1049.19,1794355200,"11-11",0],[1199.91,1794268800,"11-10",0],[1293.0,1794096000,"11-08",0]],"s":[[700.28,1798070400,"12-24",0],[588.0,1797897600,"12-22",0],[565.63,1787270400,"08-21",0],[549.79,1787184000,"08-20",0],[501.1,1787097600,"08-19",0],[484.81,1786924800,"08-17",0]],"fr":[],"fs":[[785.09,1798070400,"12-23"]]},"ZEN":{"c":3.228,"r":[[3.816,1796256000,"12-03",1],[3.947,1795132800,"11-20",1],[3.983,1796342400,"12-04",0],[4.503,1794614400,"11-14",0],[5.097,1794096000,"11-08",1],[5.445,1793318400,"10-30",1]],"s":[[3.21,1798070400,"12-24",1],[3.03,1797897600,"12-22",0]],"fr":[],"fs":[]},"ZHIPU":{"c":48.84,"r":[[62.0,1797984000,"12-23",0],[71.73,1797897600,"12-22",0],[73.59,1793232000,"10-29",0],[77.93,1791936000,"10-14",0],[79.15,1791849600,"10-13",0],[88.72,1791417600,"10-08",0]],"s":[[48.23,1796860800,"12-10",1],[47.03,1796947200,"12-11",0],[41.3,1796688000,"12-08",0],[36.65,1795737600,"11-27",0],[35.9,1795651200,"11-26",0]],"fr":[[54.12,1798416000,"12-15"],[57.89,1798416000,"12-17"]],"fs":[]},"ZRO":{"c":0.561,"r":[[0.6299,1798329600,"12-27",0],[0.9271,1796342400,"12-04",0],[1.079,1796256000,"12-03",0],[1.1528,1795478400,"11-24",1],[1.2019,1795219200,"11-21",1],[1.3128,1795132800,"11-20",0]],"s":[],"fr":[],"fs":[]}}
// <PINNED_1D_END>
