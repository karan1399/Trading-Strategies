// CoinGlass Legend Custom Indicator: SP_EMA1597_30M_BOS_OI (Chart Marker + CHAND_3.25ATR_TP8)
// Paste directly into CoinGlass Legend -> Indicators -> Custom Indicator -> Code Editor -> Save & Add (30m chart!).
//
// EXACT PARITY WITH :3058 SP_EMA1597_DRY:
//   - 30m EMA(1597) (~33.3d) plotted directly on chart
//   - 6D (288b) PosMed Log1p Liq Z-score > 1.75 (ex-current bar, zero lookahead)
//   - SHORT candidate: S-LiqZ > 1.75 + upWick >= 0.35 + close < EMA1597 -> BOS close < spike_low within 12 bars
//   - LONG  candidate: L-LiqZ > 1.75 + RSI(14) > 52  + close > EMA1597*(1+0.5%) -> BOS close > spike_high within 12 bars
//   - SL = max(3.0 * ATR14, structural_extreme +/- 0.25 * ATR14) | TP = 8.0R
//   - Exit = CHAND_3.25ATR_TP8 (NO 1.5R choke! >=2.0R trail 3.25*ATR14, floor +0.50R, max 240 bars = 5d)
//   - Watch cancel = NONE (allows double-sweep reclaims, matches empirical A/B proof)
//
// HONEST SANDBOX NOTE (verify on :3058 before acting):
//   CoinGlass Legend single-symbol JS does NOT expose BTC cross-symbol EMA1597, Spot Delta,
//   Premium bp, or 30m Open Interest (oi_c4_cf). Confirm those 4 gates in :3058 SP-1597(DRY):
//     SHORT: BTC EMA1597 <= -5.0% | fd4h>0 & sd4h<0 | prem<0 | confirm oi_chg4 <= -0.5%
//     LONG : BTC EMA1597 >  +0.5% | sp_imb1>fu_imb1 | spike oi_chg4 > 0 | confirm oi_chg4 >= 0.0%
//   Use `btcMode` input below to restrict chart arrows to the active BTC regime (0=BOTH, 1=SHORT, 2=LONG).
//   25 validated crypto assets (OV19 + 6 real-OI promoted): AAVE ADA ARB AVAX BCH BNB BTC DOGE DOT ETC ETH FIL INJ LINK LTC NEAR OP SEI SOL SUI TRX UNI XLM XRP ZEC

export default indicator({
  title: 'SP_EMA1597_30M_BOS_OI',
  overlay: true,
  channels: ['liquidation.aggregated'],
  inputs: {
    btcMode: input.int(0, { title: 'BTC Regime (0=BOTH,1=SHORT<=-5%,2=LONG>+0.5%)', min: 0, max: 2 }),
    emaLen: input.int(1597, { title: 'Trend EMA Length (30m)', min: 200, max: 3000 }),
    win: input.int(288, { title: 'Liq Z Lookback (288=6D)', min: 48, max: 672 }),
    minZ: input.float(1.75, { title: 'Min Liq Z (6D PosMed)', min: 0.5, max: 5.0 }),
    shortMinWick: input.float(0.35, { title: 'Short Min Upper Wick', min: 0.0, max: 0.9 }),
    longMinRsi: input.float(52.0, { title: 'Long Min RSI(14)', min: 0.0, max: 90.0 }),
    longMinEmaPct: input.float(0.5, { title: 'Long Asset > EMA1597 (%)', min: 0.0, max: 5.0 }),
    ttlBars: input.int(12, { title: 'BOS Expiry Bars (12=6h)', min: 1, max: 48 }),
    slMode: input.int(0, { title: 'SL Mode (0=Live 3ATR Floor,1=Ext+0.25A,2=Spike Exact)', min: 0, max: 2 }),
    trailMode: input.int(0, { title: 'Trail Mode (0=Live CHAND_3.25,1=BE@1R Trail 1R)', min: 0, max: 1 }),
    slAtrMult: input.float(3.0, { title: 'SL Floor ATR14 Mult (slMode=0)', min: 1.0, max: 6.0 }),
    slPadAtr: input.float(0.25, { title: 'Extreme Wick Pad ATR (slMode=0/1)', min: 0.0, max: 2.0 }),
    tpR: input.float(8.0, { title: 'Hard TP R-Multiple', min: 2.0, max: 12.0 }),
    chandStartR: input.float(2.0, { title: 'Trail Start R (NO 1.5R lock)', min: 1.0, max: 4.0 }),
    chandMult: input.float(3.25, { title: 'Chandelier ATR14 Mult', min: 1.5, max: 6.0 }),
    chandFloorR: input.float(0.5, { title: 'Trail Floor Lock R', min: 0.0, max: 2.0 }),
    maxHoldBars: input.int(240, { title: 'Max Hold Bars (240=5d)', min: 24, max: 720 }),
    showEma: input.bool(true, { title: 'Show 30m EMA1597' }),
    showWatches: input.bool(true, { title: 'Show Watch Levels & WS/WL' }),
    showZones: input.bool(true, { title: 'Show Risk/Reward Zones' }),
  },
  requests: () => ({ liq: request.coinglass('liquidation.aggregated') }),
  compute({ bar, data, inputs, info, n }) {
    const win = inputs.win
    const allowS = inputs.btcMode === 0 || inputs.btcMode === 1
    const allowL = inputs.btcMode === 0 || inputs.btcMode === 2
    const alphaE = 2.0 / (inputs.emaLen + 1.0)
    const alphaR = 1.0 / 14.0

    const emaSer = series.make(n)
    const watchLvlS = series.make(n)
    const watchLvlL = series.make(n)
    const entSer = series.make(n)
    const slSer = series.make(n)
    const trlSer = series.make(n)
    const tpSer = series.make(n)

    const wShortSig = series.make(n, 0)
    const wLongSig = series.make(n, 0)
    const sellSig = series.make(n, 0)
    const buySig = series.make(n, 0)
    const tpShortSig = series.make(n, 0)
    const tpLongSig = series.make(n, 0)
    const trlShortSig = series.make(n, 0)
    const trlLongSig = series.make(n, 0)
    const slShortSig = series.make(n, 0)
    const slLongSig = series.make(n, 0)

    // EMA(1597), Wilder ATR(14), Wilder RSI(14)
    const atr = new Float64Array(n)
    const rsi = new Float64Array(n)
    const ema = new Float64Array(n)
    let trSum = 0
    let ag = 0
    let al = 0
    for (let i = 0; i < n; i++) {
      const hi = bar.high[i]
      const lo = bar.low[i]
      const cl = bar.close[i]
      const pc = i > 0 ? bar.close[i - 1] : cl
      ema[i] = i === 0 ? cl : alphaE * cl + (1.0 - alphaE) * ema[i - 1]
      emaSer[i] = ema[i]

      const curTr = Math.max(hi - lo, Math.abs(hi - pc), Math.abs(lo - pc))
      if (i < 14) {
        trSum += curTr
        atr[i] = i === 13 ? trSum / 14.0 : curTr
      } else {
        atr[i] = (atr[i - 1] * 13.0 + curTr) / 14.0
      }

      if (i === 0) {
        rsi[i] = 50.0
      } else {
        const d = cl - pc
        ag = alphaR * (d > 0 ? d : 0) + (1.0 - alphaR) * ag
        al = alphaR * (d < 0 ? -d : 0) + (1.0 - alphaR) * al
        rsi[i] = al <= 1e-12 ? 100.0 : 100.0 - 100.0 / (1.0 + ag / al)
      }
    }

    // Align CoinGlass aggregated liquidations (short & long USD)
    const sLiq = new Float64Array(n)
    const lLiq = new Float64Array(n)
    const liqSeries = data && data.liq ? data.liq : null
    if (liqSeries) {
      const sArr = liqSeries.short || liqSeries.shortLiquidationUsd || liqSeries.s
      const lArr = liqSeries.long || liqSeries.longLiquidationUsd || liqSeries.l
      for (let i = 0; i < n; i++) {
        const sv = sArr ? sArr[i] : 0
        const lv = lArr ? lArr[i] : 0
        sLiq[i] = Number.isFinite(sv) && sv > 0 ? sv : 0
        lLiq[i] = Number.isFinite(lv) && lv > 0 ? lv : 0
      }
    }

    // Exact PosMed Log1p Z-score (win=288, excludes current bar i -> zero lookahead!)
    const calcPosMedZ = (arr) => {
      const out = new Float64Array(n)
      out.fill(NaN)
      const pos = []
      const bSearch = (a, x) => {
        let lo = 0
        let hi = a.length
        while (lo < hi) {
          const m = (lo + hi) >> 1
          if (a[m] < x) lo = m + 1
          else hi = m
        }
        return lo
      }
      let prevInvS = -1
      let sum1 = 0
      let sum2 = 0
      let head = 0
      let filled = 0
      const rawBuf = new Float64Array(win)
      for (let i = 0; i < n; i++) {
        const cur = arr[i]
        const pLen = pos.length
        if (filled >= 48 && pLen >= 10 && cur > 0) {
          const pm = pLen >> 1
          const medPos = (pLen & 1) === 1 ? pos[pm] : 0.5 * (pos[pm - 1] + pos[pm])
          const invS = 1.0 / Math.max(1.0, medPos)
          if (invS !== prevInvS) {
            sum1 = 0
            sum2 = 0
            for (let k = 0; k < pLen; k++) {
              const y = Math.log1p(pos[k] * invS)
              sum1 += y
              sum2 += y * y
            }
            prevInvS = invS
          }
          const mean = sum1 / filled
          const varV = sum2 / filled - mean * mean
          const sd = Math.max(0.15, Math.sqrt(varV > 0 ? varV : 0))
          out[i] = (Math.log1p(cur * invS) - mean) / sd
        }
        // Push bar i into rolling history AFTER scoring i
        if (filled === win) {
          const old = rawBuf[head]
          if (old > 0) {
            const idx = bSearch(pos, old)
            if (idx < pos.length && pos[idx] === old) pos.splice(idx, 1)
            prevInvS = -1
          }
        } else {
          filled++
        }
        rawBuf[head] = cur
        if (cur > 0) {
          pos.splice(bSearch(pos, cur), 0, cur)
          prevInvS = -1
        }
        head = (head + 1) % win
      }
      return out
    }

    const sZ = calcPosMedZ(sLiq)
    const lZ = calcPosMedZ(lLiq)

    let wS = null
    let wL = null
    let actS = null
    let actL = null
    let tCount = 0
    let tWins = 0
    let tRawR = 0

    const markActive = (act, i, isS) => {
      entSer[i] = act.entry
      if (act.trailed) trlSer[i] = act.sl
      else slSer[i] = act.sl
      tpSer[i] = act.tp
      const _ = isS
    }

    const stepActive = (act, i, isS) => {
      const sgn = isS ? -1.0 : 1.0
      const bh = bar.high[i]
      const bl = bar.low[i]
      const cl = bar.close[i]
      markActive(act, i, isS)
      // 1. SL first (conservative)
      if (isS ? bh >= act.sl : bl <= act.sl) {
        const rr = ((act.sl - act.entry) * sgn) / act.risk
        if (act.trailed) {
          if (isS) trlShortSig[i] = 1
          else trlLongSig[i] = 1
        } else {
          if (isS) slShortSig[i] = 1
          else slLongSig[i] = 1
        }
        tCount++
        if (rr > 0) tWins++
        tRawR += rr
        return null
      }
      // 2. Hard TP 8.0R
      if (isS ? bl <= act.tp : bh >= act.tp) {
        if (isS) tpShortSig[i] = 1
        else tpLongSig[i] = 1
        tCount++
        tWins++
        tRawR += inputs.tpR
        return null
      }
      // 3. Time-stop 5d (240 x 30m bars)
      if (i - act.entryIdx >= inputs.maxHoldBars) {
        const rr = ((cl - act.entry) * sgn) / act.risk
        if (isS) trlShortSig[i] = 1
        else trlLongSig[i] = 1
        tCount++
        if (rr > 0) tWins++
        tRawR += rr
        return null
      }
      // 4. Exit trailing mode: 0 = CHAND_3.25ATR_TP8 (Live Best) | 1 = BE@1R + Trail 1.0R
      const fav = isS ? bl : bh
      const barR = ((fav - act.entry) * sgn) / act.risk
      if (barR > act.maxR) act.maxR = barR
      if (inputs.trailMode === 1) {
        if (act.maxR >= 1.0) {
          const cand = act.entry + sgn * (act.maxR - 1.0) * act.risk
          if (isS ? cand < act.sl - 1e-12 : cand > act.sl + 1e-12) {
            act.sl = cand
            act.trailed = true
          }
        }
      } else if (act.maxR >= inputs.chandStartR) {
        const best = act.entry + sgn * act.maxR * act.risk
        const ch = best - sgn * inputs.chandMult * act.atrEntry
        const fl = act.entry + sgn * inputs.chandFloorR * act.risk
        const cand = isS ? Math.min(ch, fl) : Math.max(ch, fl)
        if (isS ? cand < act.sl - 1e-12 : cand > act.sl + 1e-12) {
          act.sl = cand
          act.trailed = true
        }
      }
      return act
    }

    for (let i = 0; i < n; i++) {
      const op = bar.open[i]
      const hi = bar.high[i]
      const lo = bar.low[i]
      const cl = bar.close[i]
      const at = atr[i]
      const rng = Math.max(1e-12, hi - lo)
      const upWick = (hi - Math.max(op, cl)) / rng
      const eVal = ema[i]

      if (actS) actS = stepActive(actS, i, true)
      if (actL) actL = stepActive(actL, i, false)

      if (wS) watchLvlS[i] = wS.low
      if (wL) watchLvlL[i] = wL.high

      if (i < 50 || !(at > 0)) continue

      // SHORT: S-LiqZ>1.75 + upWick>=0.35 + close<EMA1597 -> BOS close<spike_low (TTL=12, NONE cancel)
      if (allowS) {
        let confS = false
        if (wS) {
          if (hi > wS.ext) wS.ext = hi
          const ago = i - wS.idx
          if (ago > inputs.ttlBars) {
            wS = null
          } else if (cl < wS.low && ago >= 1) {
            if (cl < eVal && !actS) {
              const rawRisk = inputs.slMode === 2
                ? (wS.high - cl)
                : inputs.slMode === 1
                  ? (wS.ext + inputs.slPadAtr * at) - cl
                  : Math.max(inputs.slAtrMult * at, (wS.ext + inputs.slPadAtr * at) - cl)
              const risk = Math.max(cl * 0.0005, rawRisk)
              sellSig[i] = 1
              actS = { entryIdx: i, entry: cl, sl: cl + risk, tp: Math.max(cl * 0.05, cl - inputs.tpR * risk), risk: risk, atrEntry: at, maxR: 0, trailed: false }
              markActive(actS, i, true)
              confS = true
            }
            wS = null
          }
        }
        if (!confS && !wS && Number.isFinite(sZ[i]) && sZ[i] > inputs.minZ && upWick >= inputs.shortMinWick) {
          wS = { idx: i, low: lo, high: hi, ext: hi }
          watchLvlS[i] = lo
          wShortSig[i] = 1
        }
      }

      // LONG: L-LiqZ>1.75 + RSI(14)>52 + close>EMA1597*(1+0.5%) -> BOS close>spike_high (TTL=12, NONE cancel)
      if (allowL) {
        let confL = false
        if (wL) {
          if (lo < wL.ext) wL.ext = lo
          const ago = i - wL.idx
          if (ago > inputs.ttlBars) {
            wL = null
          } else if (cl > wL.high && ago >= 1) {
            if (cl > eVal * (1.0 + inputs.longMinEmaPct / 100.0) && !actL) {
              const rawRisk = inputs.slMode === 2
                ? (cl - wL.low)
                : inputs.slMode === 1
                  ? cl - (wL.ext - inputs.slPadAtr * at)
                  : Math.max(inputs.slAtrMult * at, cl - (wL.ext - inputs.slPadAtr * at))
              const risk = Math.max(cl * 0.0005, rawRisk)
              buySig[i] = 1
              actL = { entryIdx: i, entry: cl, sl: Math.max(cl * 0.05, cl - risk), tp: cl + inputs.tpR * risk, risk: risk, atrEntry: at, maxR: 0, trailed: false }
              markActive(actL, i, false)
              confL = true
            }
            wL = null
          }
        }
        if (!confL && !wL && Number.isFinite(lZ[i]) && lZ[i] > inputs.minZ && rsi[i] > inputs.longMinRsi) {
          wL = { idx: i, high: hi, low: lo, ext: lo }
          watchLvlL[i] = hi
          wLongSig[i] = 1
        }
      }
    }

    if (inputs.showEma) {
      plot(emaSer, { title: 'EMA1597', style: 'line', color: color.yellow, lineWidth: 2 })
    }
    if (inputs.showWatches) {
      plot(watchLvlS, { title: 'SP Watch S', style: 'stepline', color: color.orange, lineWidth: 1 })
      plot(watchLvlL, { title: 'SP Watch L', style: 'stepline', color: color.aqua, lineWidth: 1 })
      plotshape(wShortSig, { title: 'SP WS', shape: 'circle', location: 'above', size: 'tiny', color: color.orange, text: 'WS' })
      plotshape(wLongSig, { title: 'SP WL', shape: 'circle', location: 'below', size: 'tiny', color: color.aqua, text: 'WL' })
    }

    const pEnt = plot(entSer, { title: 'Entry', style: 'stepline', color: color.white, lineWidth: 1 })
    const pSl = plot(slSer, { title: 'SL', style: 'stepline', color: color.red, lineWidth: 2 })
    plot(trlSer, { title: 'CHAND8 Trail', style: 'stepline', color: color.yellow, lineWidth: 2 })
    const pTp = plot(tpSer, { title: 'TP 8R', style: 'stepline', color: color.green, lineWidth: 2 })

    if (inputs.showZones) {
      fill(pEnt, pSl, { color: color.new(color.red, 86) })
      fill(pEnt, pTp, { color: color.new(color.green, 86) })
    }

    plotshape(sellSig, { title: 'SP SHORT', shape: 'triangleDown', location: 'above', size: 'small', color: color.red, text: 'SP-S' })
    plotshape(buySig, { title: 'SP LONG', shape: 'triangleUp', location: 'below', size: 'small', color: color.green, text: 'SP-L' })
    plotshape(tpShortSig, { title: 'TP S', shape: 'flag', location: 'below', size: 'tiny', color: color.green, text: 'TP' })
    plotshape(tpLongSig, { title: 'TP L', shape: 'flag', location: 'above', size: 'tiny', color: color.green, text: 'TP' })
    plotshape(trlShortSig, { title: 'TRL S', shape: 'diamond', location: 'above', size: 'tiny', color: color.yellow, text: 'TRL' })
    plotshape(trlLongSig, { title: 'TRL L', shape: 'diamond', location: 'below', size: 'tiny', color: color.yellow, text: 'TRL' })
    plotshape(slShortSig, { title: 'SL S', shape: 'cross', location: 'above', size: 'tiny', color: color.red, text: 'SL' })
    plotshape(slLongSig, { title: 'SL L', shape: 'cross', location: 'below', size: 'tiny', color: color.red, text: 'SL' })

    log(info.symbol, 'SP_EMA1597_OI', 'n=' + n, 'trades=' + tCount, 'W=' + tWins, 'rawR=' + tRawR.toFixed(2))
  },
})
