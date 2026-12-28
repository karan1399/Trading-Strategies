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
    if (dLen < inputs.lookbackDays) {
      const warnSer = series.make(n)
      warnSer[n - 1] = bar.close[n - 1]
      plot(warnSer, {
        title: 'LTF d=' + dLen + '<' + inputs.lookbackDays + ' (auto-preload)',
        style: 'stepline',
        color: '#ff980000',
        lineWidth: 1,
      })
    }
    if (dLen < inputs.minWarmupDays + 2) {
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

    // 4. Collect all unbreached 1D ray origins (+ fresh broken S/R flip rays & 1D spike flags)
    let resLevels = []
    let supLevels = []
    let flipSup = []
    let flipRes = []
    const lSpikeDay = new Uint8Array(dLen)
    const sSpikeDay = new Uint8Array(dLen)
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

    // 5. Pick nearest unbreached ray ZONES above & below last COMPLETED 1D close (no live-tick flicker!)
    // Within each dedupPct zone, keep the OUTERMOST origin (lowest SUP / highest RES; earliest on tie)
    // so a later retest (e.g. LINK 12-22: 7.470) never hides the deeper origin shelf (12-18: 7.450).
    const lastPx = bar.close[n - 1]
    const sidePx = days[dLen - 1].cl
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
    const todayStartSec = days[dLen - 1].dayStart + 86400
    let todayHi = curHi
    let todayLo = curLo
    if (!isDaily) {
      for (let i = n - 1; i >= 0; i--) {
        const tsSec = Math.floor(bar.time[i] / 1000)
        if (tsSec < todayStartSec) break
        if (bar.high[i] > todayHi) todayHi = bar.high[i]
        if (bar.low[i] < todayLo) todayLo = bar.low[i]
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
    //    - Amber Dashed: intraday-broken today before 00:00Z close (IB-R / IB-S)
    //    - Faded Dashed: confirmed 1D-close broken flip <=10d (F-R / F-S)
    //    - Red Dashed: shadow-only 30m Short BOS-SW3 trigger (BOS-S)
    const drawRay = (o, colorHex, prefix, isTested, forceDash = false, withZone = false) => {
      const ser = series.make(n)
      const startIdx = findStartIdx(o.startSec)
      for (let i = startIdx; i < n; i++) ser[i] = o.lvl
      const opts = {
        title: prefix + ' ' + o.day,
        style: 'stepline',
        color: colorHex,
        lineWidth: inputs.lineWidth,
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
      const intraBrk = inputs.showIntradayBreak && (lastPx > o.lvl)
      const tested = o.tested || todayHi >= o.lvl
      drawRay(
        o,
        intraBrk ? '#ff9800' : inputs.resColor,
        intraBrk ? 'IB-R' : 'R',
        tested,
        intraBrk,
        inputs.showNearestZone && k === 0 && !intraBrk
      )
    }
    for (let k = 0; k < botSup.length; k++) {
      const o = botSup[k]
      const intraBrk = inputs.showIntradayBreak && (lastPx < o.lvl)
      const tested = o.tested || todayLo <= o.lvl
      drawRay(
        o,
        intraBrk ? '#ff9800' : inputs.supColor,
        intraBrk ? 'IB-S' : 'S',
        tested,
        intraBrk,
        inputs.showNearestZone && k === 0 && !intraBrk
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
      'days=' + dLen,
      'px=' + lastPx.toFixed(1),
      'RES=[' + rLog + ']',
      'SUP=[' + sLog + ']'
    )
  },
})
