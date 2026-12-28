// CoinGlass Legend Indicator: Agg Liq Z-Score (Pure Z>1.75 · win=288 Full-Visual Edition)
// Exact 1e-14 parity with liquidation_terminal/engine/z2_scores.py (posmed_log1p_z & posmed_modz_log1p).
// Defaults to Pure Z>1.75, win=288 (6d) (shortMinModZ=0, longMinModZ=0) matching live :3058.
// Backtest (48a 30m 99d, 10bp+0.10R): Z>1.75 +417.1R (PF 2.06, Sh 5.79) vs Z>2.00 +374.1R (P=0.996).
// Marginal Z in (1.75, 2.00]: 48a n=67 WR 56.7% PF 2.63; 22a 5m-exact n=55 WR 61.8% PF 3.22 (IS & OOS +).
// ModZ lines remain plotted faintly for reference; set shortMinModZ/longMinModZ > 0 to re-enable.
// Note: highlights the Z-score spike step only (does NOT apply VWAP/VolZ/EMA233/R0b/TTL watch gates).

export default indicator({
  title: 'Agg Liq Z-Score',
  overlay: false,
  channels: ['liquidation.aggregated'],
  inputs: {
    win: input.int(288, { title: 'Rolling Window (intraday 30m=288=6d)', min: 48, max: 500 }),
    autoDailyWin: input.bool(true, { title: 'Auto 1D Profile (60d window & 1D min Z)' }),
    dailyWin: input.int(60, { title: '1D Rolling Window (days)', min: 20, max: 300 }),
    dailyMinZ: input.float(1.25, { title: '1D min Z (Short & Long)' }),
    narrativeMode: input.int(0, { title: 'Mode (0=BOTH,1=SHORT,2=LONG,3=MIXED)', min: 0, max: 3 }),
    shortMinZ: input.float(1.75, { title: 'Intraday Short min Z (0=off)' }),
    shortMinModZ: input.float(0.0, { title: 'Short min ModZ (0=off)' }),
    longMinZ: input.float(1.75, { title: 'Intraday Long min Z (0=off)' }),
    longMinModZ: input.float(0.0, { title: 'Long min ModZ (0=off)' }),
    highlightBg: input.bool(true, { title: 'Highlight Watch Vertical Band' }),
    highlightBar: input.bool(true, { title: 'Highlight Watch Price Candle' }),
  },
  requests: () => ({ liq: request.coinglass('liquidation.aggregated') }),
  compute({ bar, data, inputs, n }) {
    let barSec = 1800
    if (bar && bar.time && n >= 3) {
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
    const useDaily = inputs.autoDailyWin && isDaily
    const win = useDaily ? inputs.dailyWin : inputs.win
    const minHist = isDaily ? Math.min(20, win - 1) : 48
    const effShortMinZ = useDaily ? inputs.dailyMinZ : inputs.shortMinZ
    const effLongMinZ = useDaily ? inputs.dailyMinZ : inputs.longMinZ
    const shortZ = series.make(n)
    const shortModZ = series.make(n)
    const longZNeg = series.make(n)
    const longModZNeg = series.make(n)
    const shortSig = series.make(n, 0)
    const longSig = series.make(n, 0)
    const longMzHit = series.make(n, 0)
    const allowS = inputs.narrativeMode === 0 || inputs.narrativeMode === 1
    const allowL = inputs.narrativeMode === 0 || inputs.narrativeMode === 2
    const needZS = effShortMinZ > 0
    const needMzS = inputs.shortMinModZ > 0
    const needZL = effLongMinZ > 0
    const needMzL = inputs.longMinModZ > 0

    // Binary search on sorted positive array (zero closures, zero sort!)
    const bSearch = (a, len, x) => {
      let lo = 0
      let hi = len
      while (lo < hi) {
        const mid = (lo + hi) >> 1
        if (a[mid] < x) lo = mid + 1
        else hi = mid
      }
      return lo
    }

    const valAt = (pos, zCount, idx) => (idx < zCount ? 0 : pos[idx - zCount])

    // Full-history causal rolling window (exact 1e-14 parity with Champion C engine).
    const runSide = (arr, outZ, outMz, outSig, outMzOnly, sign, minZ, minMz, needZ, needMz, allowSig) => {
      const pos = []
      const rawBuf = new Float64Array(win)
      const validBuf = new Uint8Array(win)
      let hc = 0
      let head = 0
      let filled = 0
      let prevInvS = -1
      let cachedSum = 0
      let cachedSumSq = 0

      for (let i = 0; i < n; i++) {
        const cur = arr[i]
        const pLen = pos.length
        if (hc >= minHist && pLen >= 10 && Number.isFinite(cur) && cur >= 0) {
          const pm = pLen >> 1
          const medPos = (pLen & 1) === 1 ? pos[pm] : 0.5 * (pos[pm - 1] + pos[pm])
          const invS = 1 / Math.max(1, medPos)
          const zCount = hc - pLen

          if (invS !== prevInvS) {
            let s1 = 0
            let s2 = 0
            for (let k = 0; k < pLen; k++) {
              const y = Math.log1p(pos[k] * invS)
              s1 += y
              s2 += y * y
            }
            cachedSum = s1
            cachedSumSq = s2
            prevInvS = invS
          }

          const yCur = Math.log1p(cur * invS)
          const mean = cachedSum / hc
          const varV = cachedSumSq / hc - mean * mean
          const sd = Math.max(0.15, Math.sqrt(varV > 0 ? varV : 0))
          const z = (yCur - mean) / sd

          const hm = hc >> 1
          const isOdd = (hc & 1) === 1
          let my = 0
          let uMedSq = 1
          let l = 0
          let r = 0
          if (isOdd) {
            const xv = valAt(pos, zCount, hm)
            const u = 1 + xv * invS
            my = Math.log1p(xv * invS)
            uMedSq = u * u
            l = hm - 1
            r = hm + 1
          } else {
            const xa = valAt(pos, zCount, hm - 1)
            const xb = valAt(pos, zCount, hm)
            my = 0.5 * (Math.log1p(xa * invS) + Math.log1p(xb * invS))
            uMedSq = (1 + xa * invS) * (1 + xb * invS)
            l = hm - 1
            r = hm
          }

          const steps = isOdd ? hm : hm + 1
          let prevSide = 0
          let curSide = 0
          let prevVal = 0
          let curVal = 0
          for (let s = 0; s < steps; s++) {
            prevSide = curSide
            prevVal = curVal
            if (l < 0) {
              curSide = 1
              curVal = r < zCount ? 0 : pos[r - zCount]
              r++
            } else if (r >= hc) {
              curSide = -1
              curVal = l < zCount ? 0 : pos[l - zCount]
              l--
            } else {
              const lv = l < zCount ? 0 : pos[l - zCount]
              const rv = r < zCount ? 0 : pos[r - zCount]
              if ((1 + lv * invS) * (1 + rv * invS) >= uMedSq) {
                curSide = -1
                curVal = lv
                l--
              } else {
                curSide = 1
                curVal = rv
                r++
              }
            }
          }

          const dCur = curSide > 0 ? Math.log1p(curVal * invS) - my : my - Math.log1p(curVal * invS)
          let madRaw = dCur
          if (!isOdd) {
            const dPrev = prevSide > 0 ? Math.log1p(prevVal * invS) - my : my - Math.log1p(prevVal * invS)
            madRaw = 0.5 * (dPrev + dCur)
          }

          const mad = Math.max(0.15, madRaw)
          const mz = 0.6745 * (yCur - my) / mad
          outZ[i] = sign * z
          outMz[i] = sign * mz
          if (allowSig && (needZ || needMz)) {
            const zPass = !needZ || (useDaily ? z >= minZ : z > minZ)
            const mzPass = !needMz || mz > minMz
            if (outMzOnly && needMz && mz > minMz) outMzOnly[i] = 1
            if (zPass && mzPass) outSig[i] = 1
          }
        }

        if (filled === win) {
          if (validBuf[head]) {
            const oldV = rawBuf[head]
            hc--
            if (oldV > 0) {
              const pi = bSearch(pos, pos.length, oldV)
              if (pi < pos.length) pos.splice(pi, 1)
              if (prevInvS > 0) {
                const oy = Math.log1p(oldV * prevInvS)
                cachedSum -= oy
                cachedSumSq -= oy * oy
              }
            }
          }
        } else {
          filled++
        }
        const ok = Number.isFinite(cur) && cur >= 0
        rawBuf[head] = ok ? cur : 0
        validBuf[head] = ok ? 1 : 0
        if (ok) {
          hc++
          if (cur > 0) {
            pos.splice(bSearch(pos, pos.length, cur), 0, cur)
            if (prevInvS > 0) {
              const ny = Math.log1p(cur * prevInvS)
              cachedSum += ny
              cachedSumSq += ny * ny
            }
          }
        }
        head++
        if (head === win) head = 0
      }
    }

    runSide(data.liq.short, shortZ, shortModZ, shortSig, null, 1, effShortMinZ, inputs.shortMinModZ, needZS, needMzS, allowS)
    runSide(data.liq.long, longZNeg, longModZNeg, longSig, longMzHit, -1, effLongMinZ, inputs.longMinModZ, needZL, needMzL, allowL)

    // Highlight Z-score columns that cross watch thresholds (dimmed otherwise)
    plot(shortZ, {
      title: 'Short Z',
      style: 'columns',
      color: (i) => (shortSig[i] === 1 ? '#00ff88' : '#26a69a55'),
      lineWidth: 1,
    })
    plot(shortModZ, { title: 'Short ModZ (ref)', style: 'line', color: '#ffeb3b55', lineWidth: 1 })
    plot(longZNeg, {
      title: 'Long Z (inv)',
      style: 'columns',
      color: (i) => (longSig[i] === 1 ? '#ff1744' : (longMzHit[i] === 1 ? '#ff9800bb' : '#ef535055')),
      lineWidth: 1,
    })
    plot(longModZNeg, { title: 'Long ModZ (ref)', style: 'line', color: '#2196f355', lineWidth: 1 })

    if (inputs.highlightBg) {
      bgcolor((i) => {
        const s = shortSig[i] === 1
        const l = longSig[i] === 1
        if (s && l) return '#ff980036'
        if (s) return '#00ff8830'
        if (l) return '#ff174430'
        if (longMzHit[i] === 1) return '#2196f320'
        return null
      })
    }

    if (inputs.highlightBar && !useDaily) {
      barcolor((i) => {
        const s = shortSig[i] === 1
        const l = longSig[i] === 1
        if (s && l) return '#ff9800'
        if (s) return '#ffeb3b'
        if (l) return '#00e5ff'
        return null
      })
    }

    hline(0, { title: 'Zero', color: color.gray, lineStyle: 'solid' })
    if (needZS) hline(effShortMinZ, { title: 'Short Z ' + effShortMinZ, color: '#00ff88', lineStyle: 'dashed' })
    if (needMzS) hline(inputs.shortMinModZ, { title: 'Short ModZ', color: color.yellow, lineStyle: 'dashed' })
    if (needZL) hline(-effLongMinZ, { title: 'Long Z -' + effLongMinZ, color: color.red, lineStyle: 'dashed' })
    if (needMzL) hline(-inputs.longMinModZ, { title: 'Long ModZ', color: color.blue, lineStyle: 'dashed' })
    plotshape(shortSig, { title: 'S Spike', shape: 'triangleUp', location: 'top', size: 'tiny', color: '#00ff88', text: 'S' })
    plotshape(longSig, { title: 'L Spike', shape: 'triangleDown', location: 'bottom', size: 'tiny', color: '#ff1744', text: 'L' })
  },
})
