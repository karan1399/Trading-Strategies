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
    dedupPct: input.float(0.35, { title: 'Merge Rays Closer Than (%)', min: 0.0, max: 3.0 }),
    usePinnedIntraday: input.bool(true, { title: 'Lock Fixed 1D Rays on Intraday Zoom (Zero Shift)' }),
    dashTested: input.bool(false, { title: 'Dashed If Wick-Tested (off = all solid)' }),
    showIntradayBreak: input.bool(true, { title: 'Show Intraday-Broken Rays (IB-R/IB-S Amber Dashed)' }),
    showNearestZone: input.bool(true, { title: 'Show Nearest R/S ±0.15% Zone Band' }),
    showBrokenFlips: input.bool(true, { title: 'Show Dashed Broken S/R Flips (visual / fakeout watch)' }),
    maxBrokenPerSide: input.int(2, { title: 'Max Dashed Flips Per Side', min: 1, max: 3 }),
    maxBrokenAgeDays: input.int(10, { title: 'Max Broken Flip Age (days)', min: 2, max: 30 }),
    showBearBosWatch: input.bool(true, { title: '30m Short BOS-SW3 Watch (Shadow Only)' }),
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
    const pinnedEnt = (!isDaily && inputs.usePinnedIntraday && typeof PINNED_1D === 'object')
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

    // 4. Collect unbreached 1D ray origins (immutable PINNED_1D on intraday when available, or full dynamic on 1D)
    let resLevels = []
    let supLevels = []
    let flipSup = []
    let flipRes = []
    const lSpikeDay = new Uint8Array(dLen)
    const sSpikeDay = new Uint8Array(dLen)
    let sidePx = dLen > 0 ? days[dLen - 1].cl : bar.close[n - 1]

    if (pinnedEnt) {
      resLevels = (pinnedEnt.r || []).map((x) => ({ lvl: x[0], startSec: x[1], day: x[2], tested: !!x[3] }))
      supLevels = (pinnedEnt.s || []).map((x) => ({ lvl: x[0], startSec: x[1], day: x[2], tested: !!x[3] }))
      flipRes = (pinnedEnt.fr || []).map((x) => ({ lvl: x[0], startSec: x[1], brkIdx: 0, day: x[2], tested: false }))
      flipSup = (pinnedEnt.fs || []).map((x) => ({ lvl: x[0], startSec: x[1], brkIdx: 0, day: x[2], tested: false }))
      sidePx = Number.isFinite(pinnedEnt.c) && pinnedEnt.c > 0 ? pinnedEnt.c : sidePx

      // Apply any new completed UTC 1D closes strictly AFTER PINNED_AS_OF_DAY automatically
      let postStep = 0
      for (let i = 0; i < dLen; i++) {
        const d = days[i]
        if (d.dayStart <= PINNED_AS_OF_DAY) continue
        postStep++
        sidePx = d.cl
        flipSup = flipSup.filter((f) => (postStep - f.brkIdx) <= inputs.maxBrokenAgeDays && d.cl >= f.lvl)
        flipRes = flipRes.filter((f) => (postStep - f.brkIdx) <= inputs.maxBrokenAgeDays && d.cl <= f.lvl)
        const nextRes = []
        for (let k = 0; k < resLevels.length; k++) {
          const o = resLevels[k]
          const breached = inputs.breachMode === 0 ? (d.cl > o.lvl) : (d.hi >= o.lvl)
          if (!breached) { if (d.hi >= o.lvl) o.tested = true; nextRes.push(o) }
          else flipSup.push({ lvl: o.lvl, startSec: d.dayStart, brkIdx: postStep, day: o.day, tested: false })
        }
        resLevels = nextRes
        const nextSup = []
        for (let k = 0; k < supLevels.length; k++) {
          const o = supLevels[k]
          const breached = inputs.breachMode === 0 ? (d.cl < o.lvl) : (d.lo <= o.lvl)
          if (!breached) { if (d.lo <= o.lvl) o.tested = true; nextSup.push(o) }
          else flipRes.push({ lvl: o.lvl, startSec: d.dayStart, brkIdx: postStep, day: o.day, tested: false })
        }
        supLevels = nextSup
      }
    } else {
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
const PINNED_AS_OF_DAY = 1798329600
const PINNED_1D = {"1000PEPE":{"c":0.003752,"r":[[0.004445,1794614400,"11-14",0],[0.00462,1794441600,"11-12",1],[0.005463,1768780800,"01-19",1],[0.005522,1794355200,"11-11",0],[0.005687,1793232000,"10-29",0],[0.005838,1768694400,"01-18",0]],"s":[[0.003717,1797552000,"12-18",1],[0.003629,1797465600,"12-17",0],[0.003005,1796515200,"12-06",0],[0.002567,1787097600,"08-19",1],[0.002551,1786924800,"08-17",1],[0.00243,1783036800,"07-03",0]],"fr":[],"fs":[[0.003743,1797465600,"11-20"]]},"4":{"c":0.00893,"r":[[0.010345,1798243200,"12-26",0],[0.011224,1793836800,"11-05",0],[0.012798,1793232000,"10-29",0],[0.01479,1792022400,"10-15",1],[0.01812,1791417600,"10-08",0],[0.019974,1791331200,"10-07",0]],"s":[[0.007776,1798070400,"12-24",0]],"fr":[[0.00935,1798243200,"12-25"]],"fs":[[0.008668,1798070400,"12-04"]]},"AAPL":{"c":344.6,"r":[],"s":[[327.51001,1793750400,"11-04",1],[325.070007,1789084800,"09-11",1],[315.119995,1788220800,"09-01",1],[314.549988,1787875200,"08-28",1],[307.329987,1787270400,"08-21",1],[293.76001,1782950400,"07-02",0]],"fr":[],"fs":[[341.350006,1797811200,"12-14"],[334.829987,1797552000,"12-15"],[330.149994,1797465600,"12-16"]]},"AAVE":{"c":94.25,"r":[[101.699997,1795219200,"11-21",1],[104.970001,1795132800,"11-20",1],[115.389999,1794528000,"11-13",0],[120.809998,1794441600,"11-12",0],[132.309998,1794096000,"11-08",1],[132.440002,1794268800,"11-10",0]],"s":[[90.879997,1797552000,"12-18",1],[86.190002,1797465600,"12-17",0],[84.580002,1796688000,"12-08",1],[71.099998,1782259200,"06-24",1],[67.809998,1781481600,"06-15",0],[65.209999,1781395200,"06-14",0]],"fr":[],"fs":[]},"ADA":{"c":0.1237,"r":[[0.143,1796342400,"12-04",0],[0.1459,1796256000,"12-03",0],[0.1531,1795132800,"11-20",1],[0.1689,1794614400,"11-14",0],[0.1817,1794096000,"11-08",1],[0.1995,1793836800,"11-05",0]],"s":[[0.1199,1797465600,"12-17",0]],"fr":[[0.1311,1797811200,"12-19"]],"fs":[]},"ALGO":{"c":0.1024,"r":[[0.11414,1796688000,"12-08",1],[0.12663,1796601600,"12-07",0],[0.13355,1791763200,"10-12",1],[0.13361,1790899200,"10-02",1],[0.137,1768435200,"01-15",1],[0.14047,1790640000,"09-29",1]],"s":[[0.09512,1797465600,"12-17",1],[0.09358,1797897600,"12-22",0],[0.09049,1797292800,"12-15",0]],"fr":[[0.10648,1798329600,"12-24"]],"fs":[]},"AMD":{"c":477.7,"r":[[535.549988,1794787200,"11-16",1],[555.809998,1795046400,"11-19",0],[588.460022,1794528000,"11-13",0],[594.780029,1794441600,"11-12",0],[611.380005,1791849600,"10-13",1],[614.919983,1791763200,"10-12",1]],"s":[[455.589996,1797465600,"12-17",0],[410.119995,1797379200,"12-16",0]],"fr":[],"fs":[]},"ANT":{"c":156.1,"r":[],"s":[[152.779999,1798070400,"12-24",0],[136.639999,1797984000,"12-23",0],[136.199997,1797552000,"12-18",1],[130.070007,1797465600,"12-17",0],[125.599998,1797379200,"12-16",0],[116.309998,1797206400,"12-14",0]],"fr":[],"fs":[]},"APT":{"c":0.3369,"r":[[0.3842,1796342400,"12-04",1],[0.3891,1796256000,"12-03",0],[0.4134,1795132800,"11-20",0],[0.4369,1795046400,"11-19",0],[0.4548,1794960000,"11-18",0],[0.5376,1794614400,"11-14",0]],"s":[],"fr":[[0.3392,1798329600,"12-18"],[0.3625,1797724800,"12-19"]],"fs":[]},"ARB":{"c":0.10105,"r":[[0.12257,1795132800,"11-20",1],[0.123,1796256000,"12-03",1],[0.12432,1796342400,"12-04",0],[0.14588,1794614400,"11-14",0],[0.17595,1793232000,"10-29",1],[0.18568,1792713600,"10-23",1]],"s":[[0.09956,1797465600,"12-17",1],[0.08377,1788134400,"08-31",0],[0.07497,1787097600,"08-19",0]],"fr":[],"fs":[]},"ATOM":{"c":0.919,"r":[[1.126,1796342400,"12-04",0],[1.169,1796256000,"12-03",0],[1.377,1794614400,"11-14",0],[1.538,1793836800,"11-05",0],[1.554,1793318400,"10-30",1],[1.653,1793232000,"10-29",0]],"s":[],"fr":[],"fs":[]},"AVAX":{"c":5.703,"r":[[6.335,1796342400,"12-04",0],[6.457,1796256000,"12-03",0],[7.036,1795132800,"11-20",1],[8.265,1794614400,"11-14",0],[8.855,1793836800,"11-05",1],[9.082,1793232000,"10-29",1]],"s":[[5.67,1797465600,"12-17",1]],"fr":[[6.045,1797724800,"12-19"]],"fs":[]},"AVGO":{"c":397.34,"r":[[420.519989,1786665600,"08-14",0],[427.519989,1786406400,"08-11",0],[432.950012,1780531200,"06-04",1],[508.299988,1780444800,"06-03",0]],"s":[[384.019989,1797811200,"12-21",1],[381.700012,1797552000,"12-18",1],[361.910004,1797465600,"12-17",0],[305.579987,1796774400,"12-09",0],[289.269989,1794182400,"11-09",1]],"fr":[],"fs":[[383.73999,1797552000,"08-19"],[378.959991,1797465600,"09-02"],[378.420013,1797465600,"10-08"]]},"BCH":{"c":185.3,"r":[[209.710007,1796342400,"12-04",0],[217.460007,1796256000,"12-03",0],[222.309998,1794614400,"11-14",0],[229.119995,1794528000,"11-13",0],[240.490005,1794268800,"11-10",0],[249.529999,1794096000,"11-08",0]],"s":[[174.860001,1797897600,"12-22",0],[157.380005,1796515200,"12-06",0]],"fr":[],"fs":[]},"BIRB":{"c":0.09004,"r":[[0.10566,1780012800,"05-29",1],[0.10982,1779926400,"05-28",1],[0.11674,1779840000,"05-27",1],[0.12774,1779753600,"05-26",1],[0.13364,1779494400,"05-23",1],[0.15838,1777161600,"04-26",1]],"s":[],"fr":[],"fs":[[0.07406,1797552000,"11-14"]]},"BMNR":{"c":13.68,"r":[[13.94,1798070400,"12-24",1],[14.15,1796256000,"12-03",1],[15.2,1795132800,"11-20",1],[16.540001,1794873600,"11-17",0],[17.440001,1794614400,"11-14",0],[18.629999,1794528000,"11-13",0]],"s":[[12.06,1797897600,"12-22",0],[11.76,1797552000,"12-18",0],[10.78,1797465600,"12-17",0],[10.08,1797379200,"12-16",0]],"fr":[],"fs":[[13.45,1798070400,"12-04"]]},"BMT":{"c":0.01498,"r":[[0.01877,1798070400,"12-24",0],[0.02012,1795478400,"11-24",1],[0.0241,1794614400,"11-14",0],[0.02423,1794355200,"11-11",1],[0.02529,1794528000,"11-13",0],[0.02688,1794096000,"11-08",0]],"s":[],"fr":[],"fs":[]},"BNB":{"c":464.47,"r":[[527.059998,1796342400,"12-04",0],[564.539978,1796256000,"12-03",0],[583.070007,1795132800,"11-20",1],[632.77002,1794614400,"11-14",0],[658.830017,1794528000,"11-13",0],[683.070007,1794441600,"11-12",0]],"s":[[436.299988,1797897600,"12-22",0],[429.130005,1797465600,"12-17",1]],"fr":[],"fs":[]},"BTC":{"c":49252.2,"r":[[50403.898438,1796860800,"12-10",1],[53615.300781,1796342400,"12-04",0],[59618.101562,1796256000,"12-03",0],[60549.0,1795564800,"11-25",1],[62615.398438,1795132800,"11-20",1],[64976.300781,1794960000,"11-18",0]],"s":[[46880.0,1798070400,"12-24",0],[44610.0,1797897600,"12-22",0],[43851.699219,1797465600,"12-17",1],[43780.0,1797552000,"12-18",0],[42925.199219,1796515200,"12-06",1]],"fr":[],"fs":[]},"BTW":{"c":0.5819,"r":[[1.6328,1797897600,"12-22",0],[3.3635,1797724800,"12-20",0],[3.7919,1797638400,"12-19",0],[4.09,1797292800,"12-15",0]],"s":[[0.34102,1787011200,"08-18",1],[0.318,1786924800,"08-17",1],[0.31304,1787097600,"08-19",1],[0.29288,1786838400,"08-16",1],[0.25517,1786665600,"08-14",0],[0.19782,1786579200,"08-13",0]],"fr":[[0.7735,1798329600,"12-23"],[0.936,1798070400,"11-27"],[1.1939,1797897600,"11-29"]],"fs":[]},"BZ":{"c":88.260002,"r":[[97.879997,1794182400,"11-09",0],[105.07,1793750400,"11-04",0],[107.339996,1793664000,"11-03",0],[112.010002,1793577600,"11-02",0]],"s":[[78.93,1785974400,"08-06",0],[77.169998,1783900800,"07-13",0],[72.099998,1783382400,"07-07",0]],"fr":[],"fs":[[87.889999,1797552000,"12-11"],[84.559998,1797379200,"12-14"],[83.849998,1797379200,"12-15"]]},"CAP":{"c":0.10124,"r":[[0.11163,1798070400,"12-24",0],[0.12966,1797379200,"12-16",1],[0.135,1797465600,"12-17",0]],"s":[[0.0726,1793750400,"11-04",0],[0.06792,1792713600,"10-23",1],[0.0394,1786320000,"08-10",1],[0.03431,1786147200,"08-08",0],[0.02879,1786060800,"08-07",0],[0.02398,1785369600,"07-30",0]],"fr":[],"fs":[]},"CBRS":{"c":129.41,"r":[[141.789993,1797897600,"12-22",0],[143.610001,1792022400,"10-15",1],[150.580002,1791936000,"10-14",0],[150.929993,1791849600,"10-13",0],[165.990005,1791763200,"10-12",0],[175.990005,1791417600,"10-08",0]],"s":[[126.400002,1797465600,"12-17",1],[107.290001,1797379200,"12-16",0],[90.489998,1795651200,"11-26",1],[85.419998,1795392000,"11-23",1]],"fr":[[134.279999,1797897600,"12-18"],[136.860001,1797897600,"12-21"]],"fs":[]},"CL":{"c":81.050003,"r":[[84.68,1796342400,"12-04",1],[87.629997,1796256000,"12-03",0],[87.940002,1794614400,"11-14",1],[88.220001,1794441600,"11-12",1],[88.300003,1794787200,"11-16",0],[91.190002,1794182400,"11-09",0]],"s":[[74.699997,1785974400,"08-06",0],[72.589996,1783900800,"07-13",0],[68.669998,1783382400,"07-07",0]],"fr":[[81.269997,1798070400,"12-22"]],"fs":[[80.699997,1797552000,"12-11"]]},"COIN":{"c":99.23,"r":[[111.25,1795132800,"11-20",1],[115.720001,1795046400,"11-19",0],[118.449997,1794960000,"11-18",0],[121.089996,1794700800,"11-15",1],[126.800003,1794614400,"11-14",0],[131.710007,1794528000,"11-13",0]],"s":[[94.18,1797638400,"12-19",1],[92.879997,1797897600,"12-22",0]],"fr":[],"fs":[]},"CRCL":{"c":47.8,"r":[[50.599998,1796256000,"12-03",1],[52.77,1795132800,"11-20",1],[56.759998,1795046400,"11-19",0],[58.150002,1794873600,"11-17",0],[61.779999,1794614400,"11-14",0],[64.550003,1794528000,"11-13",0]],"s":[],"fr":[],"fs":[]},"CRWV":{"c":56.43,"r":[[57.959999,1794528000,"11-13",1],[58.080002,1793577600,"11-02",1],[58.779999,1793318400,"10-30",1],[62.110001,1794355200,"11-11",0],[65.419998,1793145600,"10-28",0],[65.510002,1792540800,"10-21",0]],"s":[[49.240002,1797552000,"12-18",0],[46.91,1797465600,"12-17",0],[40.560001,1797379200,"12-16",0],[39.389999,1797206400,"12-14",0]],"fr":[],"fs":[[54.98,1797984000,"12-22"]]},"DIA":{"c":0.1504,"r":[[0.1588,1798243200,"12-26",1],[0.1857,1791417600,"10-08",1],[0.1862,1779408000,"05-22",1],[0.1862,1791676800,"10-11",1],[0.1887,1778889600,"05-16",1],[0.192,1779580800,"05-24",1]],"s":[[0.1006,1797984000,"12-23",0],[0.0985,1797465600,"12-17",1],[0.0981,1797897600,"12-22",0]],"fr":[[0.1652,1798156800,"12-24"]],"fs":[[0.1359,1797984000,"11-08"],[0.1293,1797984000,"11-12"],[0.1116,1797984000,"12-04"]]},"DOGE":{"c":0.04803,"r":[[0.05758,1796342400,"12-04",0],[0.05826,1796256000,"12-03",0],[0.06473,1794614400,"11-14",0],[0.06667,1794528000,"11-13",0],[0.06791,1794441600,"11-12",0],[0.07164,1794096000,"11-08",0]],"s":[[0.04527,1797552000,"12-18",0],[0.04388,1797465600,"12-17",0]],"fr":[[0.04958,1798243200,"12-25"]],"fs":[]},"DOT":{"c":0.5297,"r":[[0.6422,1796342400,"12-04",0],[0.6737,1796256000,"12-03",0],[0.6944,1795737600,"11-27",0],[0.7181,1795132800,"11-20",1],[0.8202,1794614400,"11-14",0],[0.8504,1794528000,"11-13",0]],"s":[],"fr":[[0.5299,1798329600,"12-17"],[0.5621,1797811200,"12-18"]],"fs":[]},"DRAM":{"c":39.94,"r":[[48.470001,1793750400,"11-04",0],[50.419998,1793577600,"11-02",0],[50.599998,1793318400,"10-30",0],[53.560001,1791936000,"10-14",1],[54.259998,1793232000,"10-29",0],[54.369999,1791849600,"10-13",1]],"s":[[37.209999,1795824000,"11-28",0],[34.84,1795737600,"11-27",0]],"fr":[[41.18,1797897600,"12-17"]],"fs":[]},"ENA":{"c":0.12591,"r":[[0.13498,1794614400,"11-14",1],[0.1426,1794528000,"11-13",0],[0.14742,1794441600,"11-12",0],[0.15886,1794096000,"11-08",0],[0.184,1793836800,"11-05",0],[0.18706,1793577600,"11-02",1]],"s":[[0.11978,1797638400,"12-19",1],[0.10154,1797465600,"12-17",0],[0.08766,1796688000,"12-08",0],[0.082,1787097600,"08-19",1],[0.07919,1785628800,"08-02",1],[0.07602,1783641600,"07-10",0]],"fr":[],"fs":[]},"ETC":{"c":4.828,"r":[[5.412,1796342400,"12-04",0],[5.566,1796256000,"12-03",0],[5.832,1795910400,"11-29",1],[6.471,1794614400,"11-14",0],[6.679,1794528000,"11-13",0],[6.91,1794096000,"11-08",1]],"s":[[4.725,1797897600,"12-22",0],[4.294,1796515200,"12-06",0]],"fr":[],"fs":[[4.65,1797465600,"12-16"]]},"ETH":{"c":1577.76,"r":[[1627.550049,1796342400,"12-04",0],[1670.699951,1796256000,"12-03",0],[1754.73999,1795737600,"11-27",0],[1769.869995,1795132800,"11-20",1],[1816.949951,1795046400,"11-19",1],[1825.780029,1794960000,"11-18",1]],"s":[[1445.099976,1797897600,"12-22",0],[1414.280029,1797552000,"12-18",0],[1355.109985,1797465600,"12-17",0],[1326.380005,1796515200,"12-06",1]],"fr":[],"fs":[[1414.969971,1797465600,"12-16"]]},"EVAA":{"c":0.4624,"r":[[0.5987,1797206400,"12-14",1],[15.1867,1796342400,"12-04",0]],"s":[[0.3908,1781395200,"06-14",1],[0.3388,1780963200,"06-09",1]],"fr":[],"fs":[]},"EWY":{"c":125.34,"r":[[140.869995,1797292800,"12-15",0],[144.529999,1797206400,"12-14",0],[157.910004,1793318400,"10-30",1],[157.910004,1793750400,"11-04",1],[158.5,1796342400,"12-04",0],[160.550003,1793577600,"11-02",0]],"s":[],"fr":[],"fs":[]},"FET":{"c":0.07744,"r":[[0.0913,1797724800,"12-20",0],[0.1211,1796342400,"12-04",0],[0.1244,1796256000,"12-03",0],[0.1491,1794614400,"11-14",0],[0.1645,1793836800,"11-05",0],[0.1687,1793318400,"10-30",0]],"s":[],"fr":[],"fs":[]},"FIGHT":{"c":0.019315,"r":[[0.037868,1797811200,"12-21",0]],"s":[[0.018996,1796515200,"12-06",1],[0.01868,1796601600,"12-07",1],[0.01773,1796342400,"12-04",1],[0.01648,1796428800,"12-05",0],[0.01238,1796083200,"12-01",0],[0.0092,1795996800,"11-30",0]],"fr":[[0.023727,1797984000,"12-09"],[0.025641,1797984000,"12-12"],[0.0264,1797897600,"12-10"]],"fs":[]},"FIL":{"c":0.4283,"r":[[0.509,1796342400,"12-04",0],[0.5248,1796256000,"12-03",0],[0.5776,1795132800,"11-20",1],[0.711,1794614400,"11-14",0],[0.7883,1794096000,"11-08",1],[0.8808,1793836800,"11-05",0]],"s":[[0.4188,1797552000,"12-18",1]],"fr":[],"fs":[]},"FRAX":{"c":0.3647,"r":[[0.3855,1780444800,"06-03",1],[0.389,1797984000,"12-23",0],[0.4065,1780358400,"06-02",1],[0.4439,1778889600,"05-16",1],[0.4743,1778803200,"05-15",0],[0.5083,1777248000,"04-27",1]],"s":[[0.3543,1798243200,"12-26",1],[0.3031,1798070400,"12-24",0],[0.2735,1797638400,"12-19",0],[0.2571,1797465600,"12-17",0],[0.1613,1797292800,"12-15",0],[0.1558,1796601600,"12-07",0]],"fr":[],"fs":[]},"GALA":{"c":0.000829,"r":[[0.000995,1798156800,"12-25",0],[0.001002,1797724800,"12-20",1],[0.001023,1797638400,"12-19",0],[0.001148,1797552000,"12-18",0],[0.001354,1796342400,"12-04",0],[0.001389,1796256000,"12-03",0]],"s":[[0.00081,1798070400,"12-24",0]],"fr":[],"fs":[]},"GOOGL":{"c":290.99,"r":[[294.950012,1796342400,"12-04",1],[297.630005,1794787200,"11-16",1],[305.440002,1794528000,"11-13",0],[326.589996,1792713600,"10-23",1],[328.040009,1793145600,"10-28",0],[334.380005,1792627200,"10-22",0]],"s":[],"fr":[],"fs":[[271.149994,1797465600,"12-11"]]},"HBAR":{"c":0.04638,"r":[[0.05449,1795132800,"11-20",1],[0.06168,1794614400,"11-14",0],[0.06455,1794528000,"11-13",0],[0.06718,1794096000,"11-08",1],[0.07354,1793836800,"11-05",0],[0.07579,1793232000,"10-29",0]],"s":[],"fr":[],"fs":[]},"HOME":{"c":0.009214,"r":[[0.009266,1798243200,"12-26",1],[0.0101,1784246400,"07-17",1],[0.01838,1784160000,"07-16",0],[0.02184,1782000000,"06-21",1],[0.02472,1781913600,"06-20",0],[0.02941,1781481600,"06-15",1]],"s":[[0.007815,1798156800,"12-25",1],[0.007304,1798070400,"12-24",1],[0.00668,1797984000,"12-23",0],[0.005524,1797897600,"12-22",0],[0.003016,1797552000,"12-18",1],[0.003003,1797811200,"12-21",0]],"fr":[],"fs":[[0.005971,1797811200,"10-08"],[0.005636,1797811200,"10-29"],[0.005552,1797811200,"11-05"]]},"HOOD":{"c":76.41,"r":[[78.540001,1797897600,"12-22",1],[87.959999,1793836800,"11-05",0],[88.010002,1793318400,"10-30",1],[88.910004,1793750400,"11-04",0],[92.589996,1793232000,"10-29",0],[96.900002,1793059200,"10-27",0]],"s":[[64.980003,1797465600,"12-17",0]],"fr":[],"fs":[]},"HYPE":{"c":69.23,"r":[[71.924004,1794614400,"11-14",1],[75.355003,1794268800,"11-10",0],[76.745003,1794182400,"11-09",0],[78.135002,1794096000,"11-08",0],[84.890999,1793836800,"11-05",0],[88.900002,1793750400,"11-04",0]],"s":[[63.380001,1797897600,"12-22",0],[62.194,1797552000,"12-18",0],[59.112,1797292800,"12-15",0],[58.338001,1796774400,"12-09",1],[57.051998,1786924800,"08-17",1],[47.063,1779235200,"05-20",0]],"fr":[],"fs":[]},"ICP":{"c":1.401,"r":[[1.887,1796342400,"12-04",0],[1.979,1796256000,"12-03",0],[2.026,1795824000,"11-28",0],[2.197,1795132800,"11-20",0],[2.507,1794614400,"11-14",1],[2.507,1794873600,"11-17",0]],"s":[[1.356,1797465600,"12-17",0]],"fr":[],"fs":[]},"INIT":{"c":0.17388,"r":[[0.3278,1760054400,"10-10",1],[0.3634,1758499200,"09-22",1],[0.4323,1755216000,"08-15",1],[0.4848,1755129600,"08-14",0],[0.5334,1753315200,"07-24",0],[0.5345,1753228800,"07-23",0]],"s":[[0.15002,1797984000,"12-23",1],[0.138,1797033600,"12-12",1],[0.08244,1795651200,"11-26",1],[0.07345,1789948800,"09-21",0],[0.06789,1789603200,"09-17",0],[0.0633,1788998400,"09-10",1]],"fr":[[0.21486,1797811200,"12-19"],[0.22706,1797811200,"12-18"],[0.26581,1797811200,"12-20"]],"fs":[]},"INJ":{"c":5.061,"r":[[6.343,1795478400,"11-24",1],[6.375,1796342400,"12-04",0],[6.383,1795219200,"11-21",1],[6.47,1796256000,"12-03",0],[7.121,1795132800,"11-20",0],[8.246,1794614400,"11-14",0]],"s":[[4.745,1797897600,"12-22",0],[4.539,1787184000,"08-20",1],[4.055,1787097600,"08-19",0],[3.797,1778198400,"05-08",0],[3.663,1777939200,"05-05",0],[3.632,1777680000,"05-02",0]],"fr":[],"fs":[]},"INTC":{"c":56.51,"r":[[62.970001,1793664000,"11-03",1],[63.91,1796342400,"12-04",0],[67.080002,1793577600,"11-02",0],[71.860001,1793318400,"10-30",0],[94.040001,1793232000,"10-29",0],[95.949997,1792540800,"10-21",1]],"s":[[53.669998,1797465600,"12-17",0],[49.900002,1775433600,"04-06",1],[49.599998,1775520000,"04-07",1],[45.799999,1775088000,"04-02",0],[43.720001,1775001600,"04-01",0]],"fr":[],"fs":[]},"JUP":{"c":0.1936,"r":[[0.2417,1796256000,"12-03",1],[0.2429,1796342400,"12-04",0],[0.2516,1795132800,"11-20",1],[0.2664,1794614400,"11-14",1],[0.2864,1793232000,"10-29",0],[0.3024,1792800000,"10-24",0]],"s":[[0.1661,1781308800,"06-13",1],[0.1656,1787097600,"08-19",0],[0.1593,1781222400,"06-12",0],[0.1469,1781136000,"06-11",0],[0.1367,1770940800,"02-13",0]],"fr":[],"fs":[]},"KORU":{"c":6.379,"r":[[9.379,1796342400,"12-04",0],[10.39,1793836800,"11-05",0],[11.63,1793750400,"11-04",0],[11.78,1793318400,"10-30",1],[12.16,1793577600,"11-02",0],[13.68,1793232000,"10-29",0]],"s":[[5.177,1795737600,"11-27",0]],"fr":[],"fs":[]},"LINK":{"c":7.7,"r":[[8.738,1796342400,"12-04",0],[8.938,1796256000,"12-03",0],[9.896,1794614400,"11-14",0],[10.243,1794528000,"11-13",0],[10.686,1794268800,"11-10",0],[10.83,1794096000,"11-08",0]],"s":[[7.45,1797552000,"12-18",0],[6.922,1797465600,"12-17",0]],"fr":[],"fs":[[7.348,1797465600,"12-14"]]},"LIT":{"c":2.6039,"r":[[2.7198,1796256000,"12-03",1],[3.2925,1794614400,"11-14",0],[3.5287,1793836800,"11-05",1],[3.5497,1792713600,"10-23",1],[3.9163,1792627200,"10-22",0],[3.9936,1791763200,"10-12",0]],"s":[[2.3107,1797465600,"12-17",1],[1.73,1782864000,"07-01",0],[1.5833,1782432000,"06-26",0],[1.1001,1779235200,"05-20",1],[0.817,1775088000,"04-02",0]],"fr":[],"fs":[]},"LTC":{"c":41.8,"r":[[49.610001,1794614400,"11-14",0],[50.389999,1794528000,"11-13",0],[52.32,1794096000,"11-08",0],[56.470001,1793318400,"10-30",1],[56.470001,1793836800,"11-05",0],[57.060001,1793750400,"11-04",0]],"s":[[40.93,1797897600,"12-22",0],[40.040001,1797552000,"12-18",0],[39.830002,1797379200,"12-16",1],[39.43,1797120000,"12-13",1],[35.869999,1796947200,"12-11",0]],"fr":[],"fs":[]},"META":{"c":730.99,"r":[[736.919983,1797897600,"12-22",1],[744.289978,1792108800,"10-16",1],[744.76001,1792022400,"10-15",1],[770.690002,1791936000,"10-14",0],[781.349976,1790294400,"09-25",0]],"s":[[728.5,1798070400,"12-24",0],[724.109985,1797984000,"12-23",0],[713.599976,1797811200,"12-21",0],[698.840027,1797552000,"12-18",0],[677.890015,1797465600,"12-17",0],[640.549988,1796774400,"12-09",1]],"fr":[[731.789978,1798243200,"12-25"]],"fs":[[716.72998,1797811200,"10-22"],[714.059998,1797552000,"10-18"]]},"MINIMAX":{"c":31.94,"r":[[35.509998,1790553600,"09-28",0],[37.529999,1790121600,"09-23",0],[40.540001,1790035200,"09-22",0],[40.880001,1789948800,"09-21",0],[41.09,1788998400,"09-10",0],[46.16,1788825600,"09-08",0]],"s":[[31.860001,1798070400,"12-24",1],[28.59,1797811200,"12-21",1],[27.040001,1797984000,"12-23",0],[26.309999,1797465600,"12-17",0],[22.549999,1796947200,"12-11",0],[19.51,1796428800,"12-05",0]],"fr":[],"fs":[[31.82,1797984000,"12-14"],[26.82,1797465600,"12-16"]]},"MMT":{"c":0.1397,"r":[[0.1689,1795824000,"11-28",1],[0.1784,1797724800,"12-20",0],[0.2037,1795737600,"11-27",1],[0.3267,1795651200,"11-26",0]],"s":[],"fr":[],"fs":[[0.1294,1797465600,"12-02"],[0.1263,1797465600,"12-04"],[0.1202,1797465600,"12-03"]]},"MRVL":{"c":159.0,"r":[[174.619995,1797897600,"12-22",0],[175.830002,1793750400,"11-04",1],[180.929993,1793664000,"11-03",0],[206.320007,1793577600,"11-02",0],[211.410004,1793318400,"10-30",0],[235.399994,1793232000,"10-29",0]],"s":[[140.539993,1796169600,"12-02",1],[139.929993,1795910400,"11-29",1],[125.589996,1795392000,"11-23",1]],"fr":[[169.059998,1797897600,"12-18"]],"fs":[]},"MSTR":{"c":65.57,"r":[[73.550003,1796342400,"12-04",0],[84.650002,1796256000,"12-03",0],[88.050003,1795132800,"11-20",1],[95.150002,1795046400,"11-19",0],[100.580002,1794960000,"11-18",0],[110.330002,1794614400,"11-14",0]],"s":[[61.07,1798070400,"12-24",0],[57.209999,1797897600,"12-22",0],[54.970001,1797552000,"12-18",0],[54.009998,1797465600,"12-17",0]],"fr":[],"fs":[[57.360001,1797552000,"12-16"]]},"MU":{"c":756.62,"r":[[820.359985,1797552000,"12-18",1],[874.52002,1793750400,"11-04",0],[915.820007,1793318400,"10-30",1],[916.150024,1793577600,"11-02",0],[967.820007,1791936000,"10-14",1],[974.820007,1793232000,"10-29",0]],"s":[[737.210022,1797379200,"12-16",0],[696.340027,1796947200,"12-11",0],[648.159973,1796774400,"12-09",0],[644.869995,1795910400,"11-29",0],[578.330017,1777939200,"05-05",1],[539.75,1777852800,"05-04",0]],"fr":[],"fs":[]},"MUU":{"c":13.32,"r":[[14.37,1797984000,"12-23",0],[15.72,1794960000,"11-18",1],[15.79,1797552000,"12-18",1],[15.94,1794873600,"11-17",1],[17.59,1797465600,"12-17",0],[19.049999,1793836800,"11-05",1]],"s":[[13.12,1797292800,"12-15",1],[12.94,1797379200,"12-16",0],[11.61,1796947200,"12-11",0],[10.71,1795910400,"11-29",1],[9.46,1795651200,"11-26",0]],"fr":[],"fs":[]},"NATGAS":{"c":3.088,"r":[[3.196,1798070400,"12-24",0],[3.38,1797465600,"12-17",0],[3.706,1796256000,"12-03",1],[3.736,1795564800,"11-25",0]],"s":[[2.73,1787011200,"08-18",0],[2.594,1777507200,"04-30",0]],"fr":[],"fs":[]},"NBIS":{"c":94.68,"r":[[100.279999,1797897600,"12-22",0],[115.349998,1795046400,"11-19",1],[118.220001,1794960000,"11-18",0],[119.669998,1794873600,"11-17",0],[131.789993,1794528000,"11-13",0],[156.729996,1793750400,"11-04",1]],"s":[[92.949997,1797465600,"12-17",1],[84.300003,1795392000,"11-23",1]],"fr":[],"fs":[]},"NEAR":{"c":2.197,"r":[[2.565,1797206400,"12-14",0],[2.968,1796428800,"12-05",1],[3.532,1796342400,"12-04",0],[3.64,1794528000,"11-13",0],[3.745,1794096000,"11-08",1],[4.077,1793836800,"11-05",0]],"s":[[2.17,1788652800,"09-06",1],[1.758,1787270400,"08-21",1],[1.58,1779148800,"05-19",1],[1.579,1779235200,"05-20",1],[1.562,1787097600,"08-19",0],[1.477,1779062400,"05-18",0]],"fr":[],"fs":[]},"NVDA":{"c":142.08,"r":[[151.339996,1796342400,"12-04",0],[153.279999,1796256000,"12-03",0],[157.339996,1796169600,"12-02",0],[157.369995,1795737600,"11-27",1],[166.789993,1794700800,"11-15",1],[166.949997,1794787200,"11-16",1]],"s":[[133.119995,1797552000,"12-18",1],[124.07,1797465600,"12-17",0]],"fr":[],"fs":[]},"O":{"c":0.1782,"r":[[0.2429,1797984000,"12-23",0],[0.3503,1797897600,"12-22",0],[0.4548,1797811200,"12-21",0],[0.5753,1797724800,"12-20",0],[0.787,1797638400,"12-19",0],[1.226,1797552000,"12-18",0]],"s":[],"fr":[[0.394,1797811200,"11-04"],[0.4161,1797811200,"11-09"],[0.4381,1797724800,"11-16"]],"fs":[]},"ONDO":{"c":0.1512,"r":[[0.1655,1797897600,"12-22",1],[0.1924,1797811200,"12-21",0],[0.2237,1797724800,"12-20",0],[0.2717,1796342400,"12-04",0],[0.2809,1796256000,"12-03",0],[0.2995,1795132800,"11-20",1]],"s":[],"fr":[[0.1982,1797724800,"12-17"]],"fs":[]},"OP":{"c":0.06219,"r":[[0.07417,1796342400,"12-04",0],[0.07515,1796256000,"12-03",0],[0.07531,1795132800,"11-20",1],[0.09294,1794614400,"11-14",0],[0.09698,1794528000,"11-13",0],[0.10243,1794096000,"11-08",1]],"s":[],"fr":[[0.06356,1798329600,"12-24"]],"fs":[]},"PAXG":{"c":3596.4,"r":[[3839.899902,1794960000,"11-18",0],[3916.5,1794528000,"11-13",0],[3994.330078,1794441600,"11-12",0],[4125.990234,1794268800,"11-10",0],[4127.069824,1792627200,"10-22",1],[4136.0,1793836800,"11-05",0]],"s":[[3550.219971,1795737600,"11-27",0],[3525.929932,1756944000,"09-04",1],[3525.120117,1795305600,"11-22",1],[3485.0,1756771200,"09-02",1],[3456.0,1756598400,"08-31",1],[3449.77002,1756684800,"09-01",1]],"fr":[],"fs":[]},"PENGU":{"c":0.003185,"r":[[0.004118,1796342400,"12-04",0],[0.004494,1796256000,"12-03",0],[0.004624,1795132800,"11-20",1],[0.005082,1794873600,"11-17",0],[0.006115,1794614400,"11-14",0],[0.006442,1794096000,"11-08",1]],"s":[[0.003139,1797465600,"12-17",1]],"fr":[],"fs":[]},"PIEVERSE":{"c":4.5171,"r":[],"s":[[3.5932,1797897600,"12-22",0],[3.4336,1796601600,"12-07",0],[2.9857,1796515200,"12-06",0],[2.4605,1795132800,"11-20",1],[2.0506,1794960000,"11-18",0],[1.777,1794873600,"11-17",0]],"fr":[],"fs":[]},"PUMP":{"c":0.003348,"r":[[0.003484,1794614400,"11-14",1],[0.003957,1794009600,"11-07",0],[0.004384,1793836800,"11-05",0],[0.004652,1793232000,"10-29",0],[0.004698,1792713600,"10-23",0],[0.006036,1791763200,"10-12",0]],"s":[[0.003044,1798156800,"12-25",1],[0.002522,1797552000,"12-18",1],[0.002405,1797465600,"12-17",0],[0.002172,1796515200,"12-06",0],[0.002101,1785801600,"08-04",1],[0.001972,1785456000,"07-31",1]],"fr":[],"fs":[]},"QQQ":{"c":678.15,"r":[[684.780029,1794787200,"11-16",0],[694.309998,1794528000,"11-13",0],[695.619995,1794441600,"11-12",0],[701.030029,1793577600,"11-02",1],[702.619995,1793750400,"11-04",0],[706.719971,1793318400,"10-30",0]],"s":[[664.429993,1797897600,"12-22",0],[660.640015,1797552000,"12-18",0],[639.599976,1797465600,"12-17",0],[623.130005,1795392000,"11-23",1],[620.289978,1795305600,"11-22",1]],"fr":[],"fs":[[657.909973,1797465600,"12-10"]]},"RENDER":{"c":1.008,"r":[[1.248,1796342400,"12-04",0],[1.289,1796256000,"12-03",0],[1.39,1795132800,"11-20",1],[1.545,1794614400,"11-14",0],[1.561,1794441600,"11-12",0],[1.719,1793232000,"10-29",0]],"s":[],"fr":[],"fs":[]},"RIVER":{"c":1.3405,"r":[[1.423,1788220800,"09-01",1],[1.429,1789257600,"09-13",1],[1.498,1788134400,"08-31",1],[1.535,1789171200,"09-12",0],[1.706,1788048000,"08-30",0],[1.856,1787875200,"08-28",0]],"s":[[0.9811,1797552000,"12-18",0]],"fr":[],"fs":[[1.295,1798329600,"09-23"],[1.237,1798070400,"10-07"],[1.226,1798070400,"10-08"]]},"SAMSUNG":{"c":135.61,"r":[[145.949997,1796860800,"12-10",0],[160.710007,1796342400,"12-04",0],[161.660004,1794528000,"11-13",0],[169.580002,1793750400,"11-04",0],[173.009995,1793577600,"11-02",0],[180.130005,1791936000,"10-14",1]],"s":[],"fr":[],"fs":[]},"SEI":{"c":0.02962,"r":[[0.03449,1796342400,"12-04",0],[0.03599,1796256000,"12-03",0],[0.03971,1795737600,"11-27",0],[0.04285,1794614400,"11-14",0],[0.04571,1794096000,"11-08",0],[0.04943,1793836800,"11-05",0]],"s":[[0.0284,1797465600,"12-17",0],[0.02647,1796428800,"12-05",0]],"fr":[],"fs":[]},"SKHY":{"c":122.99,"r":[[146.029999,1796342400,"12-04",0],[154.979996,1793750400,"11-04",0],[155.160004,1793318400,"10-30",1],[158.320007,1793577600,"11-02",0],[162.029999,1791849600,"10-13",1],[166.429993,1793232000,"10-29",0]],"s":[[115.330002,1797379200,"12-16",0],[108.57,1795392000,"11-23",1]],"fr":[],"fs":[]},"SKHYNIX":{"c":863.36,"r":[[1090.140015,1796342400,"12-04",0],[1098.890015,1793750400,"11-04",0],[1115.349976,1793577600,"11-02",0],[1167.199951,1791849600,"10-13",1],[1184.630005,1793232000,"10-29",0],[1236.339966,1791763200,"10-12",0]],"s":[[778.049988,1795392000,"11-23",1]],"fr":[],"fs":[]},"SKYAI":{"c":0.09815,"r":[[0.25805,1782604800,"06-28",0],[0.48563,1778716800,"05-14",0]],"s":[[0.04571,1797206400,"12-14",1],[0.04346,1796947200,"12-11",1],[0.04212,1797897600,"12-22",0],[0.03651,1796860800,"12-10",1],[0.036,1796688000,"12-08",1],[0.01708,1762992000,"11-13",1]],"fr":[],"fs":[]},"SNDK":{"c":87.53,"r":[[104.43,1796601600,"12-07",0],[753.140015,1795132800,"11-20",0],[848.0,1795046400,"11-19",0],[852.25,1794873600,"11-17",0],[886.559998,1794787200,"11-16",0],[967.73999,1794528000,"11-13",0]],"s":[[80.370003,1797379200,"12-16",0]],"fr":[],"fs":[]},"SNXX":{"c":14.87,"r":[[18.49,1790208000,"09-24",1],[18.719999,1796860800,"12-10",1]],"s":[[12.84,1797379200,"12-16",0],[1.998,1796256000,"12-03",1]],"fr":[],"fs":[]},"SOL":{"c":59.75,"r":[[69.870003,1796342400,"12-04",0],[71.489998,1796256000,"12-03",0],[73.540001,1795132800,"11-20",1],[78.459999,1794614400,"11-14",1],[82.379997,1794528000,"11-13",0],[86.800003,1794268800,"11-10",0]],"s":[[58.779999,1798070400,"12-24",0],[56.450001,1797897600,"12-22",0],[53.990002,1797465600,"12-17",0]],"fr":[],"fs":[]},"SOXL":{"c":38.07,"r":[[43.939999,1797897600,"12-22",0],[49.91,1796342400,"12-04",0],[54.900002,1794960000,"11-18",1],[56.080002,1794873600,"11-17",1],[56.470001,1795046400,"11-19",0],[59.189999,1794787200,"11-16",0]],"s":[[36.110001,1797465600,"12-17",1],[29.190001,1797379200,"12-16",0]],"fr":[[40.43,1797897600,"12-18"]],"fs":[[37.82,1797465600,"12-10"]]},"SOXS":{"c":37.67,"r":[[43.889999,1797465600,"12-17",0],[56.310001,1797379200,"12-16",0],[57.240002,1796774400,"12-09",1],[61.849998,1795651200,"11-26",1],[77.489998,1795392000,"11-23",0],[78.489998,1794182400,"11-09",1]],"s":[[33.5,1797897600,"12-22",0],[30.15,1791417600,"10-08",0],[28.629999,1791158400,"10-05",0]],"fr":[],"fs":[]},"SPCX":{"c":155.33,"r":[[158.289993,1792627200,"10-22",1],[163.899994,1791849600,"10-13",1],[167.25,1791763200,"10-12",0],[168.649994,1791417600,"10-08",0],[171.360001,1791331200,"10-07",0],[176.949997,1782864000,"07-01",0]],"s":[[154.770004,1798070400,"12-24",1],[150.399994,1797984000,"12-23",0],[146.039993,1797465600,"12-17",0],[145.220001,1797292800,"12-15",1],[135.179993,1796947200,"12-11",0],[130.860001,1796774400,"12-09",0]],"fr":[],"fs":[[150.529999,1797465600,"10-28"],[150.020004,1797465600,"10-23"],[148.580002,1797465600,"11-11"]]},"SPY":{"c":738.55,"r":[[740.950012,1796342400,"12-04",1],[741.700012,1795046400,"11-19",1],[742.789978,1794873600,"11-17",0],[757.039978,1794787200,"11-16",0],[763.780029,1794528000,"11-13",0],[769.809998,1793836800,"11-05",0]],"s":[[737.830017,1798156800,"12-25",0],[734.919983,1798070400,"12-24",0],[728.809998,1797638400,"12-19",1],[713.900024,1797552000,"12-18",0],[697.210022,1797465600,"12-17",0]],"fr":[],"fs":[[712.960022,1797465600,"12-14"],[706.0,1797465600,"12-15"]]},"SQQQ":{"c":38.71,"r":[[42.849998,1797552000,"12-18",0],[47.799999,1797465600,"12-17",0],[51.91,1797379200,"12-16",0],[54.470001,1795392000,"11-23",1]],"s":[[37.119999,1793232000,"10-29",0],[35.889999,1792108800,"10-16",1],[33.84,1791849600,"10-13",1],[33.669998,1791936000,"10-14",0]],"fr":[[41.57,1797552000,"11-16"],[46.43,1797465600,"12-11"]],"fs":[]},"STRK":{"c":0.05865,"r":[[0.0667,1798156800,"12-25",1],[0.07475,1792195200,"10-17",0],[0.08657,1791936000,"10-14",1],[0.08859,1792108800,"10-16",0],[0.12466,1791763200,"10-12",0],[0.2159,1763769600,"11-22",0]],"s":[[0.05343,1798070400,"12-24",0],[0.04385,1797724800,"12-20",0],[0.03194,1796428800,"12-05",0],[0.02402,1787184000,"08-20",0],[0.02237,1787097600,"08-19",0]],"fr":[],"fs":[[0.04507,1797724800,"12-16"]]},"STX":{"c":0.1761,"r":[[0.2453,1796342400,"12-04",0],[0.2621,1796256000,"12-03",0],[0.2869,1794614400,"11-14",0],[0.3703,1792627200,"10-22",0],[0.3781,1792281600,"10-18",1],[0.3927,1792195200,"10-17",0]],"s":[[0.1738,1797552000,"12-18",1],[0.1678,1797465600,"12-17",0],[0.1449,1787270400,"08-21",0],[0.1282,1787184000,"08-20",0]],"fr":[[0.177,1798329600,"12-23"]],"fs":[]},"SUI":{"c":0.5638,"r":[[0.6646,1796342400,"12-04",0],[0.6679,1796256000,"12-03",0],[0.7162,1795132800,"11-20",1],[0.799,1794614400,"11-14",0],[0.859,1794096000,"11-08",1],[0.9395,1793836800,"11-05",0]],"s":[[0.5557,1797552000,"12-18",1],[0.5233,1797465600,"12-17",0]],"fr":[[0.59,1797724800,"12-19"]],"fs":[]},"TAO":{"c":181.89,"r":[[184.389999,1796256000,"12-03",1],[193.229996,1795132800,"11-20",1],[216.830002,1794614400,"11-14",0],[217.770004,1794441600,"11-12",1],[226.839996,1794096000,"11-08",0],[238.210007,1793836800,"11-05",0]],"s":[[170.600006,1798243200,"12-26",0],[165.600006,1798070400,"12-24",0],[163.970001,1797638400,"12-19",1],[155.160004,1797552000,"12-18",0],[150.070007,1797465600,"12-17",0]],"fr":[],"fs":[]},"TIA":{"c":0.2359,"r":[[0.3095,1796342400,"12-04",0],[0.3339,1796256000,"12-03",0],[0.3849,1794614400,"11-14",0],[0.442,1794096000,"11-08",1],[0.4451,1794528000,"11-13",0],[0.4684,1793836800,"11-05",0]],"s":[],"fr":[],"fs":[]},"TQQQ":{"c":53.7,"r":[[54.93,1794873600,"11-17",1],[56.27,1795046400,"11-19",0],[58.91,1794787200,"11-16",0],[61.27,1794528000,"11-13",0],[61.84,1794355200,"11-11",0],[62.369999,1793836800,"11-05",0]],"s":[[49.709999,1797552000,"12-18",0],[45.470001,1797465600,"12-17",0]],"fr":[],"fs":[[49.93,1797465600,"12-10"]]},"TRUMP":{"c":0.7323,"r":[[0.843,1796342400,"12-04",1],[0.845,1796169600,"12-02",1],[0.888,1795824000,"11-28",1],[0.958,1795132800,"11-20",1],[1.101,1794614400,"11-14",1],[1.121,1794528000,"11-13",0]],"s":[[0.684,1795996800,"11-30",1]],"fr":[[0.7365,1798329600,"12-23"]],"fs":[]},"TRX":{"c":0.28641,"r":[[0.29184,1796256000,"12-03",0],[0.29268,1796083200,"12-01",1],[0.31076,1795132800,"11-20",1],[0.31385,1794614400,"11-14",1],[0.31559,1794528000,"11-13",0],[0.31987,1793836800,"11-05",1]],"s":[[0.28543,1798156800,"12-25",1],[0.2844,1798070400,"12-24",0],[0.27664,1797897600,"12-22",0],[0.26746,1796774400,"12-09",1],[0.25468,1796515200,"12-06",0]],"fr":[],"fs":[[0.28545,1798070400,"12-04"]]},"TSLA":{"c":393.09,"r":[[394.630005,1797897600,"12-22",1],[415.970001,1796601600,"12-07",0],[424.25,1780358400,"06-02",1],[424.380005,1780617600,"06-05",1],[433.619995,1780444800,"06-03",1],[437.910004,1782950400,"07-02",0]],"s":[[373.079987,1797552000,"12-18",0],[364.910004,1797465600,"12-17",0],[351.350006,1797206400,"12-14",0],[338.589996,1793923200,"11-06",0],[335.700012,1786665600,"08-14",1],[326.730011,1786320000,"08-10",1]],"fr":[],"fs":[[374.679993,1797552000,"12-16"],[370.399994,1797465600,"12-08"]]},"UNI":{"c":4.55,"r":[[4.602,1796342400,"12-04",1],[4.845,1796256000,"12-03",0],[4.978,1795132800,"11-20",1],[5.786,1794614400,"11-14",0],[6.098,1794528000,"11-13",0],[6.822,1794355200,"11-11",0]],"s":[[3.952,1797552000,"12-18",0],[3.835,1797465600,"12-17",0],[3.266,1787097600,"08-19",0],[3.15,1783036800,"07-03",1],[3.066,1783296000,"07-06",0],[2.775,1782950400,"07-02",0]],"fr":[],"fs":[]},"UNITREE":{"c":103.49,"r":[[114.410004,1797552000,"12-18",0]],"s":[[98.269997,1795737600,"11-27",0],[88.43,1795392000,"11-23",0],[86.599998,1793577600,"11-02",1],[86.080002,1795132800,"11-20",0],[75.57,1792627200,"10-22",1],[74.559998,1792540800,"10-21",1]],"fr":[],"fs":[]},"USAR":{"c":6.319,"r":[[6.593,1797206400,"12-14",1],[6.995,1797984000,"12-23",0],[8.096,1796342400,"12-04",0],[9.05,1793750400,"11-04",1],[9.92,1793577600,"11-02",0],[10.28,1793318400,"10-30",0]],"s":[[6.317,1798156800,"12-25",1],[5.174,1798070400,"12-24",0]],"fr":[[6.461,1798329600,"12-26"]],"fs":[[5.518,1797897600,"12-15"],[4.879,1797552000,"12-16"]]},"USELESS":{"c":0.11351,"r":[[0.14244,1793318400,"10-30",1],[0.17076,1793232000,"10-29",0],[0.18097,1791849600,"10-13",1],[0.20831,1791417600,"10-08",1],[0.20915,1791763200,"10-12",0],[0.22732,1791331200,"10-07",0]],"s":[[0.11315,1798156800,"12-25",1],[0.11174,1797724800,"12-20",1],[0.09178,1797638400,"12-19",0],[0.08408,1797465600,"12-17",0],[0.07481,1797292800,"12-15",0],[0.06563,1788134400,"08-31",1]],"fr":[],"fs":[[0.1059,1797638400,"12-03"],[0.10075,1797638400,"11-20"],[0.08518,1797465600,"12-04"]]},"VET":{"c":0.004173,"r":[[0.004659,1796256000,"12-03",1],[0.004722,1795910400,"11-29",1],[0.004805,1797811200,"12-21",0],[0.005091,1794614400,"11-14",1],[0.005125,1797724800,"12-20",0],[0.005235,1794528000,"11-13",0]],"s":[[0.004001,1797638400,"12-19",0]],"fr":[[0.004204,1798329600,"12-24"]],"fs":[]},"VVV":{"c":32.207,"r":[],"s":[[31.878,1798070400,"12-24",1],[28.52,1797724800,"12-20",1],[28.49,1797984000,"12-23",0],[28.218,1797897600,"12-22",0],[25.653999,1797552000,"12-18",0],[24.73,1797465600,"12-17",0]],"fr":[],"fs":[]},"WIF":{"c":0.1108,"r":[[0.1201,1796774400,"12-09",1],[0.14,1796256000,"12-03",1],[0.1408,1796342400,"12-04",0],[0.1493,1794614400,"11-14",0],[0.153,1794528000,"11-13",0],[0.1623,1794096000,"11-08",0]],"s":[[0.1026,1797465600,"12-17",0]],"fr":[[0.1115,1798329600,"12-24"]],"fs":[[0.1066,1797465600,"12-15"]]},"WLD":{"c":0.2467,"r":[[0.2682,1797897600,"12-22",1],[0.2964,1794614400,"11-14",0],[0.3354,1794096000,"11-08",0],[0.3823,1793836800,"11-05",0],[0.402,1793750400,"11-04",0],[0.4184,1793318400,"10-30",0]],"s":[[0.2344,1797638400,"12-19",1],[0.2185,1797552000,"12-18",0],[0.1898,1797465600,"12-17",0]],"fr":[],"fs":[[0.2386,1797638400,"12-04"]]},"WLFI":{"c":0.006445,"r":[[0.00854,1796428800,"12-05",0],[0.01166,1796342400,"12-04",0],[0.01317,1796256000,"12-03",0],[0.01527,1796169600,"12-02",0],[0.01543,1795996800,"11-30",1],[0.01869,1795910400,"11-29",0]],"s":[],"fr":[],"fs":[]},"XAG":{"c":42.799999,"r":[[46.950001,1796860800,"12-10",0],[47.57,1794960000,"11-18",0],[49.110001,1794700800,"11-15",0],[50.889999,1794528000,"11-13",0],[52.060001,1794441600,"11-12",0],[53.560001,1793836800,"11-05",1]],"s":[[41.41,1795737600,"11-27",1],[40.950001,1795651200,"11-26",1]],"fr":[],"fs":[[42.400002,1798070400,"12-22"]]},"XAU":{"c":3646.120117,"r":[[3752.459961,1797206400,"12-14",0],[3844.0,1796860800,"12-10",0],[3855.25,1794960000,"11-18",1],[3929.100098,1794528000,"11-13",0],[4007.370117,1794441600,"11-12",0],[4073.860107,1794355200,"11-11",0]],"s":[[3576.810059,1796169600,"12-02",1],[3565.0,1795737600,"11-27",0]],"fr":[[3659.0,1797811200,"12-17"]],"fs":[]},"XAUT":{"c":3606.83,"r":[[3820.879883,1796860800,"12-10",0],[3836.379883,1794960000,"11-18",0],[3913.97998,1794528000,"11-13",0],[3992.949951,1794441600,"11-12",0],[4123.330078,1794268800,"11-10",0],[4123.669922,1792627200,"10-22",1]],"s":[[3553.399902,1795737600,"11-27",0],[3547.919922,1795651200,"11-26",0],[3525.070068,1795305600,"11-22",1]],"fr":[[3628.860107,1797811200,"12-03"]],"fs":[]},"XLM":{"c":0.11321,"r":[[0.13483,1795132800,"11-20",1],[0.14669,1794614400,"11-14",0],[0.14969,1794268800,"11-10",1],[0.15065,1794528000,"11-13",0],[0.1518,1794096000,"11-08",1],[0.16919,1793836800,"11-05",0]],"s":[[0.10035,1796428800,"12-05",0]],"fr":[],"fs":[]},"XMR":{"c":397.76,"r":[[421.529999,1795996800,"11-30",0],[433.100006,1795910400,"11-29",0],[476.190002,1795737600,"11-27",0],[529.549988,1795651200,"11-26",0],[535.570007,1794614400,"11-14",0],[553.0,1794528000,"11-13",0]],"s":[[379.329987,1798156800,"12-25",0],[367.049988,1798070400,"12-24",0],[355.529999,1797638400,"12-19",1],[333.829987,1797120000,"12-13",0],[315.709991,1796688000,"12-08",0]],"fr":[],"fs":[[363.440002,1797638400,"12-04"]]},"XPD":{"c":943.599976,"r":[[981.98999,1796342400,"12-04",1],[1008.679993,1794787200,"11-16",0],[1043.23999,1794441600,"11-12",0],[1052.01001,1793059200,"10-27",1],[1065.719971,1792713600,"10-23",1],[1089.189941,1792627200,"10-22",1]],"s":[[921.690002,1798070400,"12-24",0],[905.830017,1797552000,"12-18",1],[881.219971,1796947200,"12-11",1],[865.880005,1795651200,"11-26",0]],"fr":[],"fs":[]},"XPT":{"c":1393.699951,"r":[[1398.560059,1795046400,"11-19",1],[1401.069946,1798070400,"12-24",0],[1407.849976,1796774400,"12-09",0],[1441.280029,1794960000,"11-18",0],[1584.849976,1792713600,"10-23",1],[1625.390015,1792627200,"10-22",0]],"s":[],"fr":[],"fs":[]},"XRP":{"c":0.7891,"r":[[0.8727,1796342400,"12-04",0],[0.9343,1796256000,"12-03",0],[0.9726,1795132800,"11-20",1],[1.0133,1794614400,"11-14",1],[1.0438,1794528000,"11-13",0],[1.0608,1794441600,"11-12",0]],"s":[[0.7716,1798070400,"12-24",0],[0.7349,1797897600,"12-22",0],[0.7285,1797465600,"12-17",0]],"fr":[],"fs":[]},"ZEC":{"c":795.23,"r":[[991.969971,1794528000,"11-13",0],[1049.189941,1794355200,"11-11",0],[1199.910034,1794268800,"11-10",0],[1293.0,1794096000,"11-08",0],[1334.869995,1793836800,"11-05",1],[1337.300049,1792627200,"10-22",1]],"s":[[700.280029,1798070400,"12-24",0],[588.0,1797897600,"12-22",0],[565.630005,1787270400,"08-21",0],[549.789978,1787184000,"08-20",0],[501.100006,1787097600,"08-19",0],[484.809998,1786924800,"08-17",0]],"fr":[],"fs":[[785.090027,1798070400,"12-23"]]},"ZHIPU":{"c":58.38,"r":[[62.0,1797984000,"12-23",0],[71.730003,1797897600,"12-22",0],[73.589996,1793232000,"10-29",0],[77.93,1791936000,"10-14",0],[79.150002,1791849600,"10-13",0],[88.720001,1791417600,"10-08",0]],"s":[[57.889999,1797465600,"12-17",1],[54.119999,1797292800,"12-15",0],[48.23,1796860800,"12-10",1],[47.029999,1796947200,"12-11",0],[41.299999,1796688000,"12-08",0],[36.650002,1795737600,"11-27",0]],"fr":[[60.91,1797897600,"12-18"],[66.510002,1797897600,"12-21"],[67.029999,1797897600,"12-19"]],"fs":[]},"ZHONGJI":{"c":54.67,"r":[[57.849998,1798156800,"12-25",0],[60.27,1797984000,"12-23",0],[68.800003,1797897600,"12-22",0],[77.169998,1796256000,"12-03",1],[77.339996,1796342400,"12-04",0],[83.580002,1795996800,"11-30",0]],"s":[],"fr":[[58.700001,1797984000,"11-23"],[61.549999,1797897600,"12-16"]],"fs":[]},"ZIL":{"c":0.0011,"r":[[0.001133,1798156800,"12-25",1],[0.001152,1794787200,"11-16",1],[0.001292,1794960000,"11-18",1],[0.001363,1794700800,"11-15",0],[0.001483,1794614400,"11-14",0],[0.001692,1794096000,"11-08",1]],"s":[[0.00089,1797984000,"12-23",0],[0.000704,1797465600,"12-17",0]],"fr":[],"fs":[[0.00104,1798070400,"11-19"],[0.001012,1797984000,"11-20"],[0.000994,1797984000,"12-20"]]},"\u9f99\u867e":{"c":0.013911,"r":[[0.014474,1798070400,"12-24",0],[0.0171,1794614400,"11-14",1],[0.0234,1794873600,"11-17",0],[0.029,1792281600,"10-18",0],[0.03494,1792022400,"10-15",0],[0.04854,1791936000,"10-14",0]],"s":[[0.012188,1798156800,"12-25",0],[0.00881,1797897600,"12-22",0],[0.00787,1796947200,"12-11",1],[0.006239,1780272000,"06-01",0],[0.005898,1780185600,"05-31",0]],"fr":[],"fs":[]}}
// <PINNED_1D_END>
