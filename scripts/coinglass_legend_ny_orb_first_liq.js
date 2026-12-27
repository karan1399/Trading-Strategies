export default indicator({
  title: 'NY ORB First Liq Candle + Sessions',
  overlay: true,
  channels: ['liquidation.aggregated'],
  inputs: {
    liqMode: input.int(0, { title: 'Liq Trigger (0=First>Min$, 1=Z>=MinZ, 2=Both)', min: 0, max: 2 }),
    minLiqUsd: input.float(50000.0, { title: 'Min Total Liq USD (S+L)', min: 0.0, max: 100000000.0 }),
    zWin: input.int(144, { title: 'Liq Z Lookback Bars', min: 24, max: 500 }),
    minLiqZ: input.float(1.5, { title: 'Min Liq Z-Score (mode 1/2)', min: 0.0, max: 6.0 }),
    nyStartHourET: input.int(9, { title: 'NY Open Hour (ET)', min: 0, max: 23 }),
    nyStartMinET: input.int(30, { title: 'NY Open Minute (ET)', min: 0, max: 59 }),
    nyEndHourET: input.int(16, { title: 'NY Close Hour (ET)', min: 0, max: 23 }),
    extendAllDay: input.bool(false, { title: 'Extend ORB Until Next NY' }),
    useAutoDst: input.bool(true, { title: 'Auto US/EU DST (EST/EDT & GMT/BST)' }),
    showAsiaLine: input.bool(true, { title: 'Show Asia 00:00 UTC Break' }),
    showLondonLine: input.bool(true, { title: 'Show London Open Break' }),
    showNyLines: input.bool(true, { title: 'Show NY Open & Close Breaks' }),
    shadeNySession: input.bool(true, { title: 'Subtle NY Session Tint' }),
    showOrbMid: input.bool(true, { title: 'Show ORB 50% Midline' }),
    showOrbFill: input.bool(true, { title: 'Fill ORB High-Low Box' }),
    showBreakouts: input.bool(true, { title: 'Show ORB Breakout Markers' }),
    highlightBar: input.bool(true, { title: 'Highlight First NY Liq Candle' }),
  },
  requests: () => ({ liq: request.coinglass('liquidation.aggregated') }),
  compute({ bar, data, inputs, info, n }) {
    // Auto-detect bar duration in seconds from median consecutive delta (handles 3m/5m/15m/30m/1h/4h)
    let barSec = 3600
    if (n >= 3) {
      const dts = []
      const samp = Math.min(n - 1, 60)
      for (let i = 1; i <= samp; i++) {
        const d = Math.floor((bar.time[i] - bar.time[i - 1]) / 1000)
        if (d > 0 && d <= 86400) dts.push(d)
      }
      if (dts.length > 0) {
        dts.sort((a, b) => a - b)
        barSec = dts[dts.length >> 1]
      }
    }

    // DST helpers (pure UTC math — zero locale dependency)
    // US DST: 2nd Sunday of March (07:00 UTC) -> 1st Sunday of November (06:00 UTC)
    const nthSundayUtc = (year, month0, nth) => {
      const firstDay = new Date(Date.UTC(year, month0, 1)).getUTCDay()
      const firstSun = 1 + ((7 - firstDay) % 7)
      return firstSun + (nth - 1) * 7
    }
    const lastSundayUtc = (year, month0) => {
      const lastDate = new Date(Date.UTC(year, month0 + 1, 0))
      const dow = lastDate.getUTCDay()
      return lastDate.getUTCDate() - dow
    }
    const isUsDst = (tsSec) => {
      if (!inputs.useAutoDst) return false
      const d = new Date(tsSec * 1000)
      const y = d.getUTCFullYear()
      const start = Date.UTC(y, 2, nthSundayUtc(y, 2, 2), 7, 0, 0) / 1000
      const end = Date.UTC(y, 10, nthSundayUtc(y, 10, 1), 6, 0, 0) / 1000
      return tsSec >= start && tsSec < end
    }
    const isEuDst = (tsSec) => {
      if (!inputs.useAutoDst) return false
      const d = new Date(tsSec * 1000)
      const y = d.getUTCFullYear()
      const start = Date.UTC(y, 2, lastSundayUtc(y, 2), 1, 0, 0) / 1000
      const end = Date.UTC(y, 9, lastSundayUtc(y, 9), 1, 0, 0) / 1000
      return tsSec >= start && tsSec < end
    }

    // Total aggregated liquidation USD per bar (short + long) & causal rolling log1p Z-score
    const totLiq = new Float64Array(n)
    const liqZ = new Float64Array(n)
    liqZ.fill(NaN)
    const sArr = (data && data.liq && data.liq.short) ? data.liq.short : []
    const lArr = (data && data.liq && data.liq.long) ? data.liq.long : []
    const wZ = inputs.zWin
    const logBuf = new Float64Array(wZ)
    let sum1 = 0
    let sum2 = 0
    let head = 0
    let filled = 0
    for (let i = 0; i < n; i++) {
      const sv = Number(sArr[i] || 0)
      const lv = Number(lArr[i] || 0)
      const tot = (Number.isFinite(sv) && sv > 0 ? sv : 0) + (Number.isFinite(lv) && lv > 0 ? lv : 0)
      totLiq[i] = tot
      const y = Math.log1p(tot)
      if (filled >= 24) {
        const mu = sum1 / filled
        const vr = sum2 / filled - mu * mu
        const sd = Math.max(0.25, Math.sqrt(vr > 0 ? vr : 0))
        liqZ[i] = (y - mu) / sd
      }
      if (filled === wZ) {
        const old = logBuf[head]
        sum1 -= old
        sum2 -= old * old
      } else {
        filled++
      }
      logBuf[head] = y
      sum1 += y
      sum2 += y * y
      head++
      if (head === wZ) head = 0
    }

    // Output series & markers
    const orbHiSer = series.make(n)
    const orbLoSer = series.make(n)
    const orbMidSer = series.make(n)
    const firstLiqSig = series.make(n, 0)
    const boUpSig = series.make(n, 0)
    const boDnSig = series.make(n, 0)
    const asiaLineSig = series.make(n, 0)
    const ldnLineSig = series.make(n, 0)
    const nyOpenSig = series.make(n, 0)
    const nyCloseSig = series.make(n, 0)
    const bgCode = new Int8Array(n) // 0=none, 1=asia, 2=ldn, 3=nyOpen, 4=nyClose, 5=nyTint

    // Active NY session state
    let curDayKey = -1
    let inNyPrev = false
    let orbSet = false
    let orbHi = NaN
    let orbLo = NaN
    let orbMid = NaN
    let orbBarIdx = -1
    let boUpFired = false
    let boDnFired = false
    let nySessions = 0
    let orbsFound = 0

    for (let i = 0; i < n; i++) {
      const tsSec = Math.floor(bar.time[i] / 1000)
      const dayStart = tsSec - (tsSec % 86400)
      const sod = tsSec - dayStart
      const barEndSod = sod + barSec

      const nyOffH = isUsDst(tsSec) ? 4 : 5 // EDT = UTC-4, EST = UTC-5
      const nyOpenSod = (inputs.nyStartHourET + nyOffH) * 3600 + inputs.nyStartMinET * 60
      const nyCloseSod = (inputs.nyEndHourET + nyOffH) * 3600
      const ldnOpenSod = (isEuDst(tsSec) ? 7 : 8) * 3600

      // Session vertical break markers (fire on the exact bar containing the session boundary)
      const isAsiaBreak = sod <= 0 && barEndSod > 0
      const isLdnBreak = sod <= ldnOpenSod && barEndSod > ldnOpenSod
      const isNyOpen = sod <= nyOpenSod && barEndSod > nyOpenSod
      const isNyClose = sod < nyCloseSod && barEndSod >= nyCloseSod
      const inNy = barEndSod > nyOpenSod && sod < nyCloseSod

      if (inputs.showAsiaLine && isAsiaBreak) {
        asiaLineSig[i] = 1
        bgCode[i] = 1
      }
      if (inputs.showLondonLine && isLdnBreak) {
        ldnLineSig[i] = 1
        bgCode[i] = 2
      }
      if (inputs.showNyLines && isNyOpen) {
        nyOpenSig[i] = 1
        bgCode[i] = 3
      } else if (inputs.showNyLines && isNyClose) {
        nyCloseSig[i] = 1
        bgCode[i] = 4
      } else if (inputs.shadeNySession && inNy && bgCode[i] === 0) {
        bgCode[i] = 5
      }

      // Reset ORB state on each new NY session day
      if (dayStart !== curDayKey && (isNyOpen || (inNy && !inNyPrev))) {
        curDayKey = dayStart
        orbSet = false
        orbHi = NaN
        orbLo = NaN
        orbMid = NaN
        orbBarIdx = -1
        boUpFired = false
        boDnFired = false
        nySessions++
      }

      // Detect FIRST liquidation candle inside the NY session
      if (inNy && !orbSet) {
        const tot = totLiq[i]
        const z = liqZ[i]
        const passUsd = tot > 0 && tot >= inputs.minLiqUsd
        const passZ = Number.isFinite(z) && z >= inputs.minLiqZ
        const hit =
          inputs.liqMode === 0 ? passUsd :
          inputs.liqMode === 1 ? passZ :
          (passUsd && passZ)
        if (hit) {
          orbHi = bar.high[i]
          orbLo = bar.low[i]
          orbMid = 0.5 * (orbHi + orbLo)
          orbBarIdx = i
          orbSet = true
          firstLiqSig[i] = 1
          orbsFound++
        }
      }

      // Plot active ORB levels (during NY session, or extended until next NY open if toggled)
      if (orbSet && (inNy || inputs.extendAllDay)) {
        orbHiSer[i] = orbHi
        orbLoSer[i] = orbLo
        orbMidSer[i] = orbMid
        if (inputs.showBreakouts && i > orbBarIdx) {
          const cl = bar.close[i]
          if (!boUpFired && cl > orbHi) {
            boUpSig[i] = 1
            boUpFired = true
          }
          if (!boDnFired && cl < orbLo) {
            boDnSig[i] = 1
            boDnFired = true
          }
        }
      }

      inNyPrev = inNy
    }

    // Vertical session break lines via bgcolor() + subtle NY tint
    bgcolor((i) => {
      const code = bgCode[i]
      if (code === 3) return '#ffca2855' // NY Open vertical line (bright gold)
      if (code === 4) return '#90a4ae40' // NY Close vertical line (slate)
      if (code === 2) return '#ab47bc45' // London Open vertical line (purple)
      if (code === 1) return '#26c6da45' // Asia 00:00 UTC vertical line (cyan)
      if (code === 5) return '#ffca2810' // Soft NY session shading
      return null
    })

    if (inputs.highlightBar) {
      barcolor((i) => (firstLiqSig[i] === 1 ? '#ffea00' : null))
    }

    const pHi = plot(orbHiSer, { title: 'NY ORB High', style: 'stepline', color: '#00e676', lineWidth: 2 })
    const pLo = plot(orbLoSer, { title: 'NY ORB Low', style: 'stepline', color: '#ff5252', lineWidth: 2 })
    if (inputs.showOrbMid) {
      plot(orbMidSer, { title: 'NY ORB Mid', style: 'stepline', color: '#ffd54f', lineWidth: 1 })
    }
    if (inputs.showOrbFill) {
      fill(pHi, pLo, { color: color.new('#ffca28', 86) })
    }

    plotshape(firstLiqSig, { title: '1st NY Liq ORB', shape: 'diamond', location: 'above', size: 'small', color: '#ffea00', text: 'ORB' })
    if (inputs.showBreakouts) {
      plotshape(boUpSig, { title: 'ORB Break Up', shape: 'triangleUp', location: 'below', size: 'tiny', color: '#00e676', text: 'BO+' })
      plotshape(boDnSig, { title: 'ORB Break Down', shape: 'triangleDown', location: 'above', size: 'tiny', color: '#ff5252', text: 'BO-' })
    }
    if (inputs.showAsiaLine) {
      plotshape(asiaLineSig, { title: 'Asia 00Z', shape: 'circle', location: 'bottom', size: 'tiny', color: '#26c6da', text: 'ASIA' })
    }
    if (inputs.showLondonLine) {
      plotshape(ldnLineSig, { title: 'London', shape: 'circle', location: 'bottom', size: 'tiny', color: '#ab47bc', text: 'LDN' })
    }
    if (inputs.showNyLines) {
      plotshape(nyOpenSig, { title: 'NY Open', shape: 'circle', location: 'bottom', size: 'tiny', color: '#ffca28', text: 'NY' })
      plotshape(nyCloseSig, { title: 'NY Close', shape: 'circle', location: 'bottom', size: 'tiny', color: '#90a4ae', text: 'NYC' })
    }

    log(info.symbol, 'barSec=' + barSec, 'nySessions=' + nySessions, 'orbsFound=' + orbsFound, 'mode=' + inputs.liqMode)
  },
})
