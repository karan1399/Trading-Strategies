export default indicator({
  title: 'Liq Z2 BOS Champion B',
  overlay: true,
  channels: ['liquidation.aggregated'],
  inputs: {
    win: input.int(288, { title: 'Liq Z Lookback', min: 48, max: 500 }),
    mode: input.int(1, { title: 'Mode (0=BOTH,1=SHORT,2=LONG,3=MIXED)', min: 0, max: 3 }),
    vwapMode: input.int(1, { title: 'VWAP Filter (0=CLOSE,1=WICK_CW)', min: 0, max: 1 }),
    vwapMinSd: input.float(1.1, { title: 'VWAP min SD (0=VWAP only)', min: 0.0, max: 4.0 }),
    shortMinZ: input.float(0.0, { title: 'Short min Z (0=ModZ only)' }),
    shortMinModZ: input.float(3.0, { title: 'Short min ModZ' }),
    longMinZ: input.float(3.0, { title: 'Long min Z' }),
    longMinModZ: input.float(3.0, { title: 'Long min ModZ' }),
    spikeMinVz: input.float(1.0, { title: 'Spike min VolZ' }),
    confirmMinVz: input.float(-0.5, { title: 'BOS min VolZ' }),
    confirmBars: input.int(12, { title: 'Watch Expiry Bars', min: 1, max: 48 }),
    slMode: input.int(1, { title: 'SL (0=ATR,1=StructMax)', min: 0, max: 1 }),
    slAtrMult: input.float(2.0, { title: 'SL ATR14 Floor Mult', min: 0.5, max: 6.0 }),
    slPadAtr: input.float(0.25, { title: 'Spike Wick Pad ATR', min: 0.0, max: 2.0 }),
    slMaxAtr: input.float(4.5, { title: 'SL Max ATR Cap', min: 2.0, max: 8.0 }),
    tpR: input.float(6.0, { title: 'TP R-Multiple', min: 1.0, max: 10.0 }),
    useStep4r: input.bool(true, { title: 'STEP_4R (2->.35,2.5->1.5,3.5->2.5)' }),
    r0bPct: input.float(18.0, { title: 'R0b Stretch % (0=off)', min: 0.0, max: 50.0 }),
    useTrend: input.bool(true, { title: '4H EMA233 Gate (when avail)' }),
    ema4hOverride: input.float(0.0, { title: '4H EMA233 Override (0=auto)' }),
    nyOnly: input.bool(false, { title: 'NY Session Only (14-21 UTC)' }),
    showVwap: input.bool(true, { title: 'Show Day VWAP (UTC 00:00)' }),
    showVwapBands: input.bool(true, { title: 'Show VWAP +-SD Bands' }),
    showEma: input.bool(true, { title: 'Show 4H EMA233' }),
    showWatches: input.bool(true, { title: 'Show Watch Markers' }),
    showZones: input.bool(true, { title: 'Show Risk/Reward Zones' }),
  },
  requests: () => ({ liq: request.coinglass('liquidation.aggregated') }),
  compute({ bar, data, inputs, info, n }) {
    const win = inputs.win
    const startIdx = 48
    const allowS = inputs.mode === 0 || inputs.mode === 1
    const allowL = inputs.mode === 0 || inputs.mode === 2
    const barSec = 1800
    const r0bFrac = inputs.r0bPct / 100.0
    const vwSdK = inputs.vwapMinSd

    const vwapSer = series.make(n)
    const vwapUpSer = series.make(n)
    const vwapDnSer = series.make(n)
    const trendSer = series.make(n)
    const watchLvlS = series.make(n)
    const watchLvlL = series.make(n)

    const entSer = series.make(n)
    const slSer = series.make(n)
    const trlSer = series.make(n)
    const tpSer = series.make(n)

    const wShortSig = series.make(n, 0)
    const wLongSig = series.make(n, 0)
    const sellNySig = series.make(n, 0)
    const sellOffSig = series.make(n, 0)
    const buySig = series.make(n, 0)
    const tpShortSig = series.make(n, 0)
    const tpLongSig = series.make(n, 0)
    const trlShortSig = series.make(n, 0)
    const trlLongSig = series.make(n, 0)
    const slShortSig = series.make(n, 0)
    const slLongSig = series.make(n, 0)

    // Wilder ATR(14)
    const tr = series.make(n, 0)
    const atr = series.make(n, 0)
    let trSum = 0
    for (let i = 0; i < n; i++) {
      const hi = bar.high[i]
      const lo = bar.low[i]
      const pc = i > 0 ? bar.close[i - 1] : bar.close[i]
      const t1 = hi - lo
      const t2 = Math.abs(hi - pc)
      const t3 = Math.abs(lo - pc)
      const curTr = t1 > t2 ? (t1 > t3 ? t1 : t3) : (t2 > t3 ? t2 : t3)
      tr[i] = Number.isFinite(curTr) ? curTr : 0
      if (i < 14) {
        trSum += tr[i]
        atr[i] = i === 13 ? trSum / 14 : tr[i]
      } else {
        atr[i] = (atr[i - 1] * 13 + tr[i]) / 14
      }
    }

    // Verified: Legend bar.volume is already quote volume USD
    const qvol = new Float64Array(n)
    for (let i = 0; i < n; i++) {
      const v = bar.volume[i]
      qvol[i] = Number.isFinite(v) && v >= 0 ? v : 0
    }

    // Exact fast full-history rolling Z / ModZ (algebraic MAD on sorted pos[], zero sort callbacks)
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
    const calcLiqScores = (arr, needZ) => {
      const outZ = new Float64Array(n)
      const outMz = new Float64Array(n)
      outZ.fill(NaN)
      outMz.fill(NaN)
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
        if (hc >= 48 && pLen >= 10 && Number.isFinite(cur) && cur > 0) {
          const pm = pLen >> 1
          const medPos = (pLen & 1) === 1 ? pos[pm] : 0.5 * (pos[pm - 1] + pos[pm])
          const invS = 1 / Math.max(1, medPos)
          const zCount = hc - pLen

          if (needZ && invS !== prevInvS) {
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
          if (needZ) {
            const mean = cachedSum / hc
            const varV = cachedSumSq / hc - mean * mean
            const sd = Math.max(0.15, Math.sqrt(varV > 0 ? varV : 0))
            outZ[i] = (yCur - mean) / sd
          } else {
            outZ[i] = 0
          }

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
          outMz[i] = 0.6745 * (yCur - my) / Math.max(0.15, madRaw)
        }

        if (filled === win) {
          if (validBuf[head]) {
            const oldV = rawBuf[head]
            hc--
            if (oldV > 0) {
              const pi = bSearch(pos, pos.length, oldV)
              if (pi < pos.length) pos.splice(pi, 1)
              if (needZ && prevInvS > 0) {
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
            if (needZ && prevInvS > 0) {
              const ny = Math.log1p(cur * prevInvS)
              cachedSum += ny
              cachedSumSq += ny * ny
            }
          }
        }
        head++
        if (head === win) head = 0
      }
      return [outZ, outMz]
    }

    const needZS = inputs.shortMinZ > 0
    const needZL = inputs.longMinZ > 0
    const [sZ, sMz] = allowS ? calcLiqScores(data.liq.short, needZS) : [null, null]
    const [lZ, lMz] = allowL ? calcLiqScores(data.liq.long, needZL) : [null, null]

    // Causal CUSUM_up across full history (only used for R0b stretch rescue)
    const cusum = new Float64Array(n)
    if (r0bFrac > 0 && (inputs.ema4hOverride > 0 || n >= 1864)) {
      const rets = new Float64Array(n)
      for (let i = 1; i < n; i++) {
        const cp = bar.close[i - 1]
        const cc = bar.close[i]
        if (cp > 0 && cc > 0 && Number.isFinite(cp) && Number.isFinite(cc)) {
          rets[i] = Math.log(cc / cp)
        }
      }
      let cAcc = 0
      for (let i = 1; i < n; i++) {
        if (i >= 24) {
          const lo = i - 48 > 1 ? i - 48 : 1
          const cnt = i - lo
          if (cnt >= 12) {
            let sumR = 0
            for (let k = lo; k < i; k++) sumR += rets[k]
            const mu = sumR / cnt
            let sq = 0
            for (let k = lo; k < i; k++) {
              const d = rets[k] - mu
              sq += d * d
            }
            const sd = Math.sqrt(sq / (cnt > 1 ? cnt - 1 : 1))
            if (sd > 1e-5) {
              const nextA = cAcc + rets[i] / sd - 0.5
              cAcc = nextA > 0 ? nextA : 0
            }
          }
        }
        cusum[i] = cAcc
        if (cAcc > 6.0) cAcc = 0
      }
    }

    // Closed 1H EMA(233) for R0b stretch rescue only (NEVER replaces 4H macro trend!)
    const ema1h = series.make(n)
    const alpha233 = 2.0 / 234.0
    let bkt1 = -1
    let close1 = 0
    let e1Val = na
    for (let i = 0; i < n; i++) {
      const tsSec = Math.floor(bar.time[i] / 1000)
      const cl = bar.close[i]
      if (cl > 0 && Number.isFinite(cl)) {
        const bkt = Math.floor(tsSec / 3600) * 3600
        if (bkt1 >= 0 && bkt !== bkt1) {
          e1Val = isNa(e1Val) ? close1 : alpha233 * close1 + (1 - alpha233) * e1Val
        }
        bkt1 = bkt
        close1 = cl
        if ((tsSec + barSec) % 3600 === 0) {
          e1Val = isNa(e1Val) ? cl : alpha233 * cl + (1 - alpha233) * e1Val
          bkt1 = -1
        }
      }
      ema1h[i] = e1Val
    }

    // Closed 4H EMA(233) (SMA233 seed)
    const ema4h = series.make(n)
    let bkt4 = -1
    let close4 = 0
    let e4Val = na
    let h4SeedLen = 0
    let h4SeedSum = 0
    let h4Ready = 0
    for (let i = 0; i < n; i++) {
      const tsSec = Math.floor(bar.time[i] / 1000)
      const cl = bar.close[i]
      if (cl > 0 && Number.isFinite(cl)) {
        const bkt = Math.floor(tsSec / 14400) * 14400
        if (bkt4 >= 0 && bkt !== bkt4) {
          if (h4SeedLen < 233) {
            h4SeedSum += close4
            h4SeedLen++
            if (h4SeedLen === 233) {
              e4Val = h4SeedSum / 233
              h4Ready++
            }
          } else {
            e4Val = alpha233 * close4 + (1 - alpha233) * e4Val
            h4Ready++
          }
        }
        bkt4 = bkt
        close4 = cl
        if ((tsSec + barSec) % 14400 === 0) {
          if (h4SeedLen < 233) {
            h4SeedSum += cl
            h4SeedLen++
            if (h4SeedLen === 233) {
              e4Val = h4SeedSum / 233
              h4Ready++
            }
          } else {
            e4Val = alpha233 * cl + (1 - alpha233) * e4Val
            h4Ready++
          }
          bkt4 = -1
        }
      }
      ema4h[i] = e4Val
    }

    const use4h = h4Ready > 0
    const useOverride = inputs.ema4hOverride > 0
    const has4hGate = use4h || useOverride
    const trendMode = !inputs.useTrend ? 'OFF' : (useOverride ? '4H_OVR' : (use4h ? '4H_E233' : 'MODE_ONLY'))

    // 48-bar log1p(qvol) pop Z-score (rolling O(1) prefix sum)
    const lv = new Float64Array(n)
    for (let i = 0; i < n; i++) lv[i] = Math.log1p(qvol[i])
    const volZAt = (i) => {
      if (i < 48) return null
      let sum = 0
      let sumSq = 0
      for (let k = i - 48; k < i; k++) {
        const y = lv[k]
        sum += y
        sumSq += y * y
      }
      const mu = sum / 48
      const varV = sumSq / 48 - mu * mu
      const sd = Math.sqrt(varV > 0 ? varV : 0)
      if (sd < 1e-6) return null
      return (lv[i] - mu) / sd
    }

    // Day VWAP + Volume-Weighted SD (strictly resets at UTC 00:00)
    let vwDay = -1
    let vwSpv = 0
    let vwSp2v = 0
    let vwSv = 0
    let wS = null
    let wL = null
    let activeS = null
    let activeL = null
    let openUntilS = -1
    let openUntilL = -1
    let tCount = 0
    let tWins = 0
    let tRawR = 0
    let tTierR = 0

    const markActive = (trd, i) => {
      entSer[i] = trd.entry
      tpSer[i] = trd.tp
      if (trd.trailed) trlSer[i] = trd.sl
      else slSer[i] = trd.sl
    }

    loop(n, (i) => {
      const tsSec = Math.floor(bar.time[i] / 1000)
      const day = Math.floor(tsSec / 86400)
      const hourUtc = Math.floor((tsSec % 86400) / 3600)
      const isNy = hourUtc >= 14 && hourUtc < 21
      if (day !== vwDay) {
        vwDay = day
        vwSpv = 0
        vwSp2v = 0
        vwSv = 0
      }
      const hi = bar.high[i]
      const lo = bar.low[i]
      const cl = bar.close[i]
      const op = bar.open[i]
      const qv = qvol[i]
      const tp3 = (hi + lo + cl) / 3
      vwSpv += tp3 * qv
      vwSp2v += tp3 * tp3 * qv
      vwSv += qv
      const dayVwap = vwSv > 0 ? vwSpv / vwSv : cl
      const vwVar = vwSv > 0 ? vwSp2v / vwSv - dayVwap * dayVwap : 0
      const vwSd = Math.sqrt(vwVar > 0 ? vwVar : 0)
      const vwBandSd = vwSdK > 0 ? vwSdK : 1.1
      const vwapUp = dayVwap + vwBandSd * vwSd
      const vwapDn = dayVwap - vwBandSd * vwSd

      vwapSer[i] = dayVwap
      vwapUpSer[i] = vwapUp
      vwapDnSer[i] = vwapDn

      const eRef = useOverride ? inputs.ema4hOverride : (use4h ? ema4h[i] : na)
      trendSer[i] = eRef

      const updTrade = (trd, isShort) => {
        if (!trd) return null
        if (i <= trd.entryIdx) return trd
        markActive(trd, i)
        if (isShort) {
          if (hi >= trd.sl) {
            const fill = op > trd.sl ? op : trd.sl
            const rOut = (trd.entry - fill) / trd.risk
            tCount++
            if (rOut > 0) tWins++
            tRawR += rOut
            tTierR += rOut * trd.mult
            if (trd.trailed) trlShortSig[i] = 1
            else slShortSig[i] = 1
            openUntilS = i
            return null
          }
          if (lo <= trd.tp) {
            tCount++
            tWins++
            tRawR += inputs.tpR
            tTierR += inputs.tpR * trd.mult
            tpShortSig[i] = 1
            openUntilS = i
            return null
          }
          const favR = (trd.entry - lo) / trd.risk
          if (favR > trd.maxR) trd.maxR = favR
          if (inputs.useStep4r) {
            const lockR = trd.maxR >= 3.5 ? 2.5 : (trd.maxR >= 2.5 ? 1.5 : (trd.maxR >= 2.0 ? 0.35 : -999))
            if (lockR > -900) {
              const cand = trd.entry - lockR * trd.risk
              if (cand < trd.sl) {
                trd.sl = cand
                trd.trailed = true
              }
            }
          }
        } else {
          if (lo <= trd.sl) {
            const fill = op < trd.sl ? op : trd.sl
            const rOut = (fill - trd.entry) / trd.risk
            tCount++
            if (rOut > 0) tWins++
            tRawR += rOut
            tTierR += rOut * trd.mult
            if (trd.trailed) trlLongSig[i] = 1
            else slLongSig[i] = 1
            openUntilL = i
            return null
          }
          if (hi >= trd.tp) {
            tCount++
            tWins++
            tRawR += inputs.tpR
            tTierR += inputs.tpR * trd.mult
            tpLongSig[i] = 1
            openUntilL = i
            return null
          }
          const favR = (hi - trd.entry) / trd.risk
          if (favR > trd.maxR) trd.maxR = favR
          if (inputs.useStep4r) {
            const lockR = trd.maxR >= 3.5 ? 2.5 : (trd.maxR >= 2.5 ? 1.5 : (trd.maxR >= 2.0 ? 0.35 : -999))
            if (lockR > -900) {
              const cand = trd.entry + lockR * trd.risk
              if (cand > trd.sl) {
                trd.sl = cand
                trd.trailed = true
              }
            }
          }
        }
        return trd
      }

      if (activeS) activeS = updTrade(activeS, true)
      if (activeL) activeL = updTrade(activeL, false)

      if (i < startIdx) return
      if (wS) watchLvlS[i] = wS.low
      if (wL) watchLvlL[i] = wL.high
      if (i === n - 1) return

      const atrI = atr[i] > 0 ? atr[i] : Math.max(hi - lo, cl * 0.002)
      const e1 = ema1h[i]
      const cu = cusum[i]
      const dE4Pct = !isNa(eRef) && eRef > 0 ? Math.abs(cl - eRef) / eRef : null

      // Champion C: WICK_CW (high >= Day VWAP + SD && close > VWAP) vs strict CLOSE_GE
      const vwOkS = vwSdK > 0 ? (inputs.vwapMode === 1 ? (cl > dayVwap && hi >= vwapUp) : (vwSd > 0 && cl >= vwapUp)) : (cl > dayVwap)
      const vwOkL = vwSdK > 0 ? (inputs.vwapMode === 1 ? (cl < dayVwap && lo <= vwapDn) : (vwSd > 0 && cl <= vwapDn)) : (cl < dayVwap)

      const needVz = (wS !== null) || (wL !== null) || (allowS && Number.isFinite(sMz[i]) && vwOkS) || (allowL && Number.isFinite(lMz[i]) && vwOkL)
      const vz = needVz ? volZAt(i) : null

      if (allowS) {
        const tOkS = !inputs.useTrend || !has4hGate || (!isNa(eRef) && cl < eRef)
        let confirmedS = false
        if (wS) {
          const ago = i - wS.idx
          if (ago > inputs.confirmBars || !tOkS) {
            wS = null
          } else if (cl < wS.low && ago >= 1) {
            let r0bOk = true
            if (r0bFrac > 0 && has4hGate && dE4Pct !== null && dE4Pct > r0bFrac) {
              r0bOk = !isNa(e1) && cl < e1 && wS.cusum >= 3.0
            }
            const sessOk = !inputs.nyOnly || isNy
            if (vz !== null && vz >= inputs.confirmMinVz && r0bOk && sessOk && !activeS && i > openUntilS) {
              let risk = inputs.slAtrMult * atrI
              if (inputs.slMode === 1) {
                const ds = Math.abs((wS.high + inputs.slPadAtr * atrI) - cl)
                const cap = inputs.slMaxAtr * atrI
                risk = ds > risk ? (ds < cap ? ds : cap) : risk
              }
              const slPx = cl + risk
              const tpPx = cl - inputs.tpR * risk
              const mult = isNy ? 1.0 : 0.5
              if (isNy) sellNySig[i] = 1
              else sellOffSig[i] = 1
              activeS = { entryIdx: i, entry: cl, sl: slPx, tp: tpPx, risk: risk, maxR: 0, trailed: false, mult: mult }
              markActive(activeS, i)
              confirmedS = true
            }
            wS = null
          }
        }
        if (!confirmedS && tOkS && Number.isFinite(sMz[i]) && vwOkS && vz !== null && vz >= (wS ? 0.0 : inputs.spikeMinVz)) {
          const zOk = (!needZS || sZ[i] > inputs.shortMinZ) && sMz[i] > inputs.shortMinModZ
          let r0bOk = true
          if (r0bFrac > 0 && has4hGate && dE4Pct !== null && dE4Pct > r0bFrac) {
            r0bOk = !isNa(e1) && cl < e1 && cu >= 3.0
          }
          if (zOk && r0bOk) {
            wS = { idx: i, low: lo, high: hi, z: sZ[i], mz: sMz[i], cusum: cu }
            watchLvlS[i] = lo
            wShortSig[i] = 1
          }
        }
      }

      if (allowL) {
        const tOkL = !inputs.useTrend || !has4hGate || (!isNa(eRef) && cl > eRef)
        let confirmedL = false
        if (wL) {
          const ago = i - wL.idx
          if (ago > inputs.confirmBars || !tOkL) {
            wL = null
          } else if (cl > wL.high && ago >= 1) {
            const sessOk = !inputs.nyOnly || isNy
            if (vz !== null && vz >= inputs.confirmMinVz && sessOk && !activeL && i > openUntilL) {
              let risk = inputs.slAtrMult * atrI
              if (inputs.slMode === 1) {
                const ds = Math.abs(cl - (wL.low - inputs.slPadAtr * atrI))
                const cap = inputs.slMaxAtr * atrI
                risk = ds > risk ? (ds < cap ? ds : cap) : risk
              }
              const slPx = cl - risk
              const tpPx = cl + inputs.tpR * risk
              const mult = isNy ? 1.0 : 0.5
              buySig[i] = 1
              activeL = { entryIdx: i, entry: cl, sl: slPx, tp: tpPx, risk: risk, maxR: 0, trailed: false, mult: mult }
              markActive(activeL, i)
              confirmedL = true
            }
            wL = null
          }
        }
        if (!confirmedL && tOkL && Number.isFinite(lMz[i]) && vwOkL && vz !== null && vz >= (wL ? 0.0 : inputs.spikeMinVz)) {
          const zOk = (!needZL || lZ[i] > inputs.longMinZ) && lMz[i] > inputs.longMinModZ
          if (zOk) {
            wL = { idx: i, high: hi, low: lo, z: lZ[i], mz: lMz[i] }
            watchLvlL[i] = hi
            wLongSig[i] = 1
          }
        }
      }
    })

    if (inputs.showVwap) {
      plot(vwapSer, { title: 'Day VWAP UTC', style: 'line', color: color.white, lineWidth: 1 })
    }
    if (inputs.showVwapBands) {
      plot(vwapUpSer, { title: 'VWAP +SD', style: 'line', color: color.orange, lineWidth: 1 })
      plot(vwapDnSer, { title: 'VWAP -SD', style: 'line', color: color.blue, lineWidth: 1 })
    }
    if (inputs.showEma) {
      plot(trendSer, { title: '4H EMA233', style: 'line', color: color.aqua, lineWidth: 1 })
    }
    if (inputs.showWatches) {
      plot(watchLvlS, { title: 'Watch S', style: 'stepline', color: color.orange, lineWidth: 1 })
      plot(watchLvlL, { title: 'Watch L', style: 'stepline', color: color.aqua, lineWidth: 1 })
      plotshape(wShortSig, { title: 'Watch S', shape: 'circle', location: 'above', size: 'tiny', color: color.orange, text: 'WS' })
      plotshape(wLongSig, { title: 'Watch L', shape: 'circle', location: 'below', size: 'tiny', color: color.aqua, text: 'WL' })
    }

    const pEnt = plot(entSer, { title: 'Entry', style: 'stepline', color: color.white, lineWidth: 1 })
    const pSl = plot(slSer, { title: 'SL', style: 'stepline', color: color.red, lineWidth: 2 })
    plot(trlSer, { title: 'Trail', style: 'stepline', color: color.yellow, lineWidth: 2 })
    const pTp = plot(tpSer, { title: 'TP', style: 'stepline', color: color.green, lineWidth: 2 })

    if (inputs.showZones) {
      fill(pEnt, pSl, { color: color.new(color.red, 86) })
      fill(pEnt, pTp, { color: color.new(color.green, 86) })
    }

    plotshape(sellNySig, { title: 'SELL NY 1x', shape: 'triangleDown', location: 'above', size: 'small', color: color.red, text: 'NY 1x' })
    plotshape(sellOffSig, { title: 'SELL Off 0.5x', shape: 'triangleDown', location: 'above', size: 'tiny', color: color.orange, text: '0.5x' })
    plotshape(buySig, { title: 'BUY BOS', shape: 'triangleUp', location: 'below', size: 'small', color: color.green, text: 'BUY' })

    plotshape(tpShortSig, { title: 'TP S', shape: 'flag', location: 'below', size: 'tiny', color: color.green, text: 'TP' })
    plotshape(tpLongSig, { title: 'TP L', shape: 'flag', location: 'above', size: 'tiny', color: color.green, text: 'TP' })
    plotshape(trlShortSig, { title: 'TRL S', shape: 'diamond', location: 'above', size: 'tiny', color: color.yellow, text: 'TRL' })
    plotshape(trlLongSig, { title: 'TRL L', shape: 'diamond', location: 'below', size: 'tiny', color: color.yellow, text: 'TRL' })
    plotshape(slShortSig, { title: 'SL S', shape: 'cross', location: 'above', size: 'tiny', color: color.red, text: 'SL' })
    plotshape(slLongSig, { title: 'SL L', shape: 'cross', location: 'below', size: 'tiny', color: color.red, text: 'SL' })

    log(info.symbol, 'n=' + n, 'vwSD=' + vwSdK, 'trend=' + trendMode, 'trades=' + tCount, 'W=' + tWins, 'rawR=' + tRawR.toFixed(2), 'tierR=' + tTierR.toFixed(2))
  },
})
