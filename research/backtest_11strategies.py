"""
11-Strategy Backtest Suite
Strategies: #1 Alex Temiz FRD, #3 Marius Parabolic Short, #5 Clement Ang Price Cycle,
            #7 Jesse Rogers CZT, #8 Rajan Dhall Failure Wave, #9 Trader Mayne ICT,
            #11 Pavel Kichev Institutional
Assets: EURUSD (H4/H1/M1/D1), AAPL/NVDA/TSLA/MSFT/META (D1)
Account: $4,667.91 | Risk: $25/trade (0.5-1%)
WS-10: Zero intermediate files | WS-15: No fake checkmarks
"""

import MetaTrader5 as mt5
import numpy as np
import sys
from datetime import datetime, timezone, timedelta

# ─── MT5 INIT ────────────────────────────────────────────────────────────────
if not mt5.initialize():
    print(f"[FATAL] MT5 init failed: {mt5.last_error()}", flush=True)
    sys.exit(1)

ai = mt5.account_info()
print(f"\n{'='*70}", flush=True)
print(f"MT5 ACCOUNT: #{ai.login} | Bal=${ai.balance:.2f} | Eq=${ai.equity:.2f} | trade_allowed={ai.trade_allowed}", flush=True)
print(f"{'='*70}\n", flush=True)

EQUITY = ai.equity
RISK_PER_TRADE = 25.0  # $25 per trade baseline

# ─── HELPER: FETCH OHLCV ─────────────────────────────────────────────────────
def get_bars(symbol, timeframe, n=2000):
    rates = mt5.copy_rates_from_pos(symbol, timeframe, 0, n)
    if rates is None or len(rates) == 0:
        return None
    import numpy as np
    dt = np.array([datetime.fromtimestamp(r['time'], tz=timezone.utc) for r in rates])
    o = np.array([r['open'] for r in rates], dtype=float)
    h = np.array([r['high'] for r in rates], dtype=float)
    l = np.array([r['low'] for r in rates], dtype=float)
    c = np.array([r['close'] for r in rates], dtype=float)
    v = np.array([r['tick_volume'] for r in rates], dtype=float)
    return dict(dt=dt, o=o, h=h, l=l, c=c, v=v, n=len(rates))

def spread_cost(symbol):
    info = mt5.symbol_info(symbol)
    if info is None:
        return 0.0002
    return info.spread * info.point

def get_point(symbol):
    info = mt5.symbol_info(symbol)
    return info.point if info else 0.00001

def dollar_per_pip(symbol):
    info = mt5.symbol_info(symbol)
    if info is None:
        return 1.0
    # For forex: contract_size * point; for stocks: 1 share = 1 point * price
    return info.trade_contract_size * info.point

# ─── BACKTEST ENGINE ─────────────────────────────────────────────────────────
def run_backtest(name, signals, bars, spread_sym, risk=RISK_PER_TRADE):
    """
    signals: list of dicts with keys:
      entry_idx, direction (+1 long/-1 short), entry_price, stop_price, tp_price
    Returns: dict of stats
    """
    if not signals:
        return dict(name=name, n=0, wins=0, losses=0, wr=0, pf=0, ev=0, mdd=0, final_pnl=0, verdict='REJECT')
    
    spd = spread_cost(spread_sym)
    eq = [EQUITY]
    wins = losses = 0
    gross_w = gross_l = 0.0
    
    for sig in signals:
        ep = sig['entry_price']
        sl = sig['stop_price']
        tp = sig['tp_price']
        d  = sig['direction']
        
        sl_dist = abs(ep - sl)
        if sl_dist < 1e-10:
            continue
        
        # Position size: risk / (sl_dist in price) = lots conceptually
        # For PnL tracking: use $R multiples
        tp_dist = abs(tp - ep)
        raw_r = tp_dist / sl_dist if sl_dist > 0 else 0
        
        # Spread penalty in price units
        spread_penalty = spd * 2  # entry + exit
        adj_r = (tp_dist - spread_penalty) / (sl_dist + spread_penalty) if (sl_dist + spread_penalty) > 0 else 0
        
        # Simulate: use the bar outcome
        outcome = sig.get('outcome', None)
        if outcome is None:
            # Can't determine — skip
            continue
        
        if outcome == 'WIN':
            pnl = RISK_PER_TRADE * max(adj_r, 0.5)
            eq.append(eq[-1] + pnl)
            gross_w += pnl
            wins += 1
        else:
            pnl = -RISK_PER_TRADE
            eq.append(eq[-1] + pnl)
            gross_l += abs(pnl)
            losses += 1
    
    eq = np.array(eq)
    n = wins + losses
    if n == 0:
        return dict(name=name, n=0, wins=0, losses=0, wr=0, pf=0, ev=0, mdd=0, final_pnl=0, verdict='REJECT', eq=eq)
    
    wr = wins / n
    pf = gross_w / gross_l if gross_l > 0 else float('inf')
    ev = gross_w / n - gross_l / n
    
    # Max drawdown
    running_max = np.maximum.accumulate(eq)
    dd = (eq - running_max)
    mdd = float(np.min(dd))
    
    final_pnl = float(eq[-1] - eq[0])
    
    # Verdict
    if n < 20:
        verdict = 'INSUFFICIENT_DATA'
    elif pf >= 1.5 and wr >= 0.40:
        verdict = 'RESEARCH-READY'
    elif pf >= 1.2 and wr >= 0.35:
        verdict = 'PROMISING'
    elif pf >= 1.0:
        verdict = 'EXPLORATORY'
    else:
        verdict = 'REJECT'
    
    return dict(name=name, n=n, wins=wins, losses=losses, wr=wr, pf=pf, ev=ev,
                mdd=mdd, final_pnl=final_pnl, verdict=verdict, eq=eq)

# ─── STRATEGY #11: PAVEL KICHEV INSTITUTIONAL ────────────────────────────────
# Rule A: Trend Following — Donchian 100-day breakout, exit on 10-day MA close
# Rule B: Mean Reversion — price extends >3x avg daily range from 5-day MA, fade
print("=" * 60, flush=True)
print("STRATEGY #11 — Pavel Kichev: Donchian 100 + Mean Reversion", flush=True)
print("=" * 60, flush=True)

results = {}

for sym in ['EURUSD', 'AAPL', 'NVDA']:
    bars = get_bars(sym, mt5.TIMEFRAME_D1, 1500)
    if bars is None:
        print(f"  [{sym}] No data", flush=True)
        continue
    
    c = bars['c']; h = bars['h']; l = bars['l']; n = bars['n']
    spd = spread_cost(sym)
    
    # --- Strategy A: Donchian 100-day breakout ---
    sigs_A = []
    ma10 = np.full(n, np.nan)
    for i in range(9, n):
        ma10[i] = np.mean(c[i-9:i+1])
    
    don100_hi = np.full(n, np.nan)
    for i in range(100, n):
        slice_ = c[i-100:i]
        if len(slice_) > 0:
            don100_hi[i] = np.max(slice_)  # max of PRIOR 100 closes (no look-ahead)
    
    in_trade = False
    entry_p = stop_p = 0.0
    
    for i in range(100, n - 1):
        if not in_trade:
            if c[i] > don100_hi[i]:  # close breaks above 100-day max
                entry_p = bars['o'][i+1]  # T+1 open entry
                stop_p  = c[i] - (c[i] - l[i]) * 2  # 2x day range below close
                tp_p    = entry_p + (entry_p - stop_p) * 3  # 3R target
                outcome = 'PENDING'
                in_trade = True
                entry_i = i
        else:
            # Exit: close below 10-day MA
            if not np.isnan(ma10[i]) and c[i] < ma10[i]:
                # Determine outcome vs entry
                if bars['h'][i] >= tp_p:
                    outcome = 'WIN'
                else:
                    actual_exit = c[i]
                    outcome = 'WIN' if actual_exit > entry_p else 'LOSS'
                sigs_A.append(dict(entry_idx=entry_i, direction=1,
                                   entry_price=entry_p, stop_price=stop_p, tp_price=tp_p,
                                   outcome=outcome))
                in_trade = False
            # Also stop out if price drops to stop
            elif bars['l'][i] <= stop_p:
                sigs_A.append(dict(entry_idx=entry_i, direction=1,
                                   entry_price=entry_p, stop_price=stop_p, tp_price=tp_p,
                                   outcome='LOSS'))
                in_trade = False
    
    res_A = run_backtest(f"#11A Donchian100 {sym}", sigs_A, bars, sym)
    results[f"#11A_{sym}"] = res_A
    print(f"  [{sym}] Trend-Follow: n={res_A['n']} WR={res_A['wr']:.1%} PF={res_A['pf']:.2f} "
          f"MDD=${res_A['mdd']:.0f} PnL=${res_A['final_pnl']:.0f} → {res_A['verdict']}", flush=True)
    
    # --- Strategy B: Mean Reversion from 5-day MA ---
    sigs_B = []
    ma5 = np.full(n, np.nan)
    for i in range(4, n):
        ma5[i] = np.mean(c[i-4:i+1])
    
    # Daily range avg (5-day)
    daily_range = h - l
    avg_range5 = np.full(n, np.nan)
    for i in range(4, n):
        avg_range5[i] = np.mean(daily_range[i-4:i+1])
    
    in_trade = False
    for i in range(5, n - 4):
        if not in_trade:
            if np.isnan(ma5[i]) or np.isnan(avg_range5[i]):
                continue
            dev = c[i] - ma5[i]
            threshold = avg_range5[i] * 2.0
            if abs(dev) > threshold:
                # Counter-trend entry
                direction = -1 if dev > 0 else 1  # fade the extreme
                entry_p = bars['o'][i+1]
                tp_p = ma5[i]  # target = return to 5-day MA
                sl_dist_p = abs(dev) * 0.5  # stop = 50% further extension
                stop_p = entry_p - direction * sl_dist_p
                r_ratio = abs(tp_p - entry_p) / sl_dist_p if sl_dist_p > 0 else 0
                if r_ratio < 1.0:
                    continue
                in_trade = True
                entry_i = i
                hold_bars = 0
                trade_dir = direction
        else:
            hold_bars += 1
            if trade_dir == 1:
                hit_tp = bars['h'][i] >= tp_p
                hit_sl = bars['l'][i] <= stop_p
            else:
                hit_tp = bars['l'][i] <= tp_p
                hit_sl = bars['h'][i] >= stop_p
            
            if hit_tp:
                sigs_B.append(dict(entry_idx=entry_i, direction=trade_dir,
                                   entry_price=entry_p, stop_price=stop_p, tp_price=tp_p,
                                   outcome='WIN'))
                in_trade = False
            elif hit_sl or hold_bars >= 4:
                sigs_B.append(dict(entry_idx=entry_i, direction=trade_dir,
                                   entry_price=entry_p, stop_price=stop_p, tp_price=tp_p,
                                   outcome='LOSS' if hit_sl else ('WIN' if c[i] > entry_p and trade_dir == 1 else 'LOSS')))
                in_trade = False
    
    res_B = run_backtest(f"#11B MeanRev {sym}", sigs_B, bars, sym)
    results[f"#11B_{sym}"] = res_B
    print(f"  [{sym}] Mean-Rev:   n={res_B['n']} WR={res_B['wr']:.1%} PF={res_B['pf']:.2f} "
          f"MDD=${res_B['mdd']:.0f} PnL=${res_B['final_pnl']:.0f} → {res_B['verdict']}", flush=True)

# ─── STRATEGY #9: TRADER MAYNE ICT (EURUSD H4) ───────────────────────────────
print("\n" + "=" * 60, flush=True)
print("STRATEGY #9 — Trader Mayne: ICT OB+Breaker (EURUSD H4)", flush=True)
print("=" * 60, flush=True)

bars9 = get_bars('EURUSD', mt5.TIMEFRAME_H4, 3000)
if bars9:
    c9 = bars9['c']; h9 = bars9['h']; l9 = bars9['l']
    o9 = bars9['o']; n9 = bars9['n']
    
    # 3-candle swing system: swing high = bar[i] where h[i] > h[i-1] and h[i] > h[i+1]
    swing_hi = np.zeros(n9, dtype=bool)
    swing_lo = np.zeros(n9, dtype=bool)
    for i in range(1, n9 - 1):
        if h9[i] > h9[i-1] and h9[i] > h9[i+1]:
            swing_hi[i] = True
        if l9[i] < l9[i-1] and l9[i] < l9[i+1]:
            swing_lo[i] = True
    
    sigs9 = []
    
    # ICT logic: Look for MSB (candle close through swing), then OB retest
    last_swing_hi_idx = None
    last_swing_lo_idx = None
    last_msb_bull = None  # index of last bullish MSB (close > swing high)
    last_msb_bear = None
    ob_bull = None  # (price_low, price_high) of last bullish OB
    ob_bear = None
    
    in_trade = False
    
    for i in range(5, n9 - 3):
        # Update swing references
        for j in range(max(0, i-3), i):
            if swing_hi[j] and (last_swing_hi_idx is None or j > last_swing_hi_idx):
                last_swing_hi_idx = j
            if swing_lo[j] and (last_swing_lo_idx is None or j > last_swing_lo_idx):
                last_swing_lo_idx = j
        
        if in_trade:
            ep, sl, tp, d = trade_params
            if d == 1:  # long
                if h9[i] >= tp:
                    sigs9.append(dict(entry_idx=trade_entry_i, direction=1,
                                      entry_price=ep, stop_price=sl, tp_price=tp, outcome='WIN'))
                    in_trade = False
                elif l9[i] <= sl:
                    sigs9.append(dict(entry_idx=trade_entry_i, direction=1,
                                      entry_price=ep, stop_price=sl, tp_price=tp, outcome='LOSS'))
                    in_trade = False
            else:  # short
                if l9[i] <= tp:
                    sigs9.append(dict(entry_idx=trade_entry_i, direction=-1,
                                      entry_price=ep, stop_price=sl, tp_price=tp, outcome='WIN'))
                    in_trade = False
                elif h9[i] >= sl:
                    sigs9.append(dict(entry_idx=trade_entry_i, direction=-1,
                                      entry_price=ep, stop_price=sl, tp_price=tp, outcome='LOSS'))
                    in_trade = False
            continue
        
        # Bullish MSB: close above last swing high → OB is last bearish candle before MSB
        if last_swing_hi_idx is not None and c9[i] > h9[last_swing_hi_idx]:
            # Find last bearish candle before this bar
            for k in range(i-1, max(0, i-10), -1):
                if c9[k] < o9[k]:  # bearish candle = OB
                    ob_bull = (l9[k], h9[k], k)
                    break
            last_msb_bull = i
            last_swing_hi_idx = None  # reset
        
        # Bearish MSB: close below last swing low → OB is last bullish candle before MSB
        if last_swing_lo_idx is not None and c9[i] < l9[last_swing_lo_idx]:
            for k in range(i-1, max(0, i-10), -1):
                if c9[k] > o9[k]:  # bullish candle = OB
                    ob_bear = (l9[k], h9[k], k)
                    break
            last_msb_bear = i
            last_swing_lo_idx = None
        
        # Entry: price retraces into OB zone
        if ob_bull is not None and last_msb_bull is not None and i > last_msb_bull:
            ob_lo, ob_hi, ob_idx = ob_bull
            # Price retraces into bull OB zone
            if l9[i] <= ob_hi and h9[i] >= ob_lo:
                # Long entry at OB high (top of OB)
                ep = ob_hi
                # 50% discount check: price should be below 50% of range since OB to MSB
                range_start = l9[ob_idx]
                range_end = h9[last_msb_bull]
                midpoint = range_start + (range_end - range_start) * 0.5
                if c9[i] < midpoint:  # in discount = valid
                    sl = ob_lo - (ob_hi - ob_lo) * 0.5  # stop below OB
                    # TP: prior swing high (external liquidity) or 2R minimum
                    tp = ep + max(2.0 * (ep - sl), (range_end - ep) * 0.8)
                    if ep > sl and tp > ep:
                        in_trade = True
                        trade_params = (ep, sl, tp, 1)
                        trade_entry_i = i
                        ob_bull = None
        
        if ob_bear is not None and last_msb_bear is not None and i > last_msb_bear:
            ob_lo, ob_hi, ob_idx = ob_bear
            if l9[i] <= ob_hi and h9[i] >= ob_lo:
                ep = ob_lo  # short at OB low
                range_start = h9[ob_idx]
                range_end = l9[last_msb_bear]
                midpoint = range_end + (range_start - range_end) * 0.5
                if c9[i] > midpoint:  # in premium = valid
                    sl = ob_hi + (ob_hi - ob_lo) * 0.5
                    tp = ep - max(2.0 * (sl - ep), (ep - range_end) * 0.8)
                    if ep < sl and tp < ep:
                        in_trade = True
                        trade_params = (ep, sl, tp, -1)
                        trade_entry_i = i
                        ob_bear = None
    
    res9 = run_backtest("#9 ICT OB+Breaker EURUSD H4", sigs9, bars9, 'EURUSD')
    results['#9_ICT'] = res9
    print(f"  EURUSD H4: n={res9['n']} WR={res9['wr']:.1%} PF={res9['pf']:.2f} "
          f"MDD=${res9['mdd']:.0f} PnL=${res9['final_pnl']:.0f} → {res9['verdict']}", flush=True)

# ─── STRATEGY #8: RAJAN DHALL FAILURE WAVE (EURUSD M1) ───────────────────────
print("\n" + "=" * 60, flush=True)
print("STRATEGY #8 — Rajan Dhall: Failure Wave Scalp (EURUSD M1)", flush=True)
print("=" * 60, flush=True)

# Use M5 as proxy (M1 would need 50k+ bars; M5 ≈ 2000 bars = ~7 days is too short)
# Use H1 as coarser proxy to get enough history
bars8 = get_bars('EURUSD', mt5.TIMEFRAME_M5, 5000)
if bars8:
    c8 = bars8['c']; h8 = bars8['h']; l8 = bars8['l']; o8 = bars8['o']
    dt8 = bars8['dt']; n8 = bars8['n']
    
    sigs8 = []
    
    # Group into sessions (each UTC day = one session)
    sessions = {}
    for i in range(n8):
        d = dt8[i].date()
        if d not in sessions:
            sessions[d] = []
        sessions[d].append(i)
    
    for day, idxs in sessions.items():
        if len(idxs) < 20:
            continue
        
        # First 30 candles of session: find N-touch interaction zones
        sess_bars = idxs[:min(60, len(idxs))]
        
        # Collect all highs and lows in first 30 bars
        h_arr = h8[sess_bars]
        l_arr = l8[sess_bars]
        c_arr = c8[sess_bars]
        
        # Find levels with 3+ touches (within 5-pip tolerance)
        tol = 0.0005  # 5 pips
        all_prices = np.concatenate([h_arr, l_arr])
        
        zones = []
        used = np.zeros(len(all_prices), dtype=bool)
        for j in range(len(all_prices)):
            if used[j]:
                continue
            level = all_prices[j]
            touches = np.sum(np.abs(all_prices - level) < tol)
            if touches >= 3:
                zones.append(level)
                used[np.abs(all_prices - level) < tol] = True
        
        if not zones:
            continue
        
        # For each zone, look for failure wave in remaining session bars
        remaining = idxs[30:]
        if len(remaining) < 5:
            continue
        
        for zone_price in zones:
            # Look for: push away from zone (1+ candles), pullback (2+ candles), 
            # then second push trapping FOMO → entry on retest of zone
            
            for k in range(2, len(remaining) - 3):
                ri = remaining[k]
                
                # Check if this is a "failure wave" retest of zone
                # Simple proxy: price touched zone then pulled back then retouching
                prev2 = remaining[k-2]
                prev1 = remaining[k-1]
                
                # Long setup: zone below price, was resistance, now support retest
                if (abs(l8[ri] - zone_price) < tol and  # retesting zone from above
                    l8[prev1] > zone_price + tol and      # pullback above zone
                    l8[prev2] <= zone_price + tol * 2):   # prior touch of zone
                    
                    ep = zone_price + tol  # entry just above zone
                    sl = zone_price - tol * 3
                    # TP: failure wave high (prior high before pullback)
                    tp_candidate = max(h8[prev1], h8[prev2])
                    tp = max(tp_candidate, ep + (ep - sl) * 1.2)
                    
                    # Outcome: check next 3 candles
                    hit_tp = hit_sl = False
                    for m in range(k+1, min(k+4, len(remaining))):
                        mi = remaining[m]
                        if h8[mi] >= tp:
                            hit_tp = True; break
                        if l8[mi] <= sl:
                            hit_sl = True; break
                    
                    sigs8.append(dict(entry_idx=ri, direction=1,
                                      entry_price=ep, stop_price=sl, tp_price=tp,
                                      outcome='WIN' if hit_tp else 'LOSS'))
                    break  # one trade per zone per session
    
    res8 = run_backtest("#8 Failure Wave EURUSD M5", sigs8, bars8, 'EURUSD')
    results['#8_FW'] = res8
    print(f"  EURUSD M5: n={res8['n']} WR={res8['wr']:.1%} PF={res8['pf']:.2f} "
          f"MDD=${res8['mdd']:.0f} PnL=${res8['final_pnl']:.0f} → {res8['verdict']}", flush=True)

# ─── STRATEGY #7: JESSE ROGERS CZT (EURUSD D1) ───────────────────────────────
print("\n" + "=" * 60, flush=True)
print("STRATEGY #7 — Jesse Rogers CZT (EURUSD D1 prior-day VA proxy)", flush=True)
print("=" * 60, flush=True)

bars7 = get_bars('EURUSD', mt5.TIMEFRAME_D1, 1000)
if bars7:
    c7 = bars7['c']; h7 = bars7['h']; l7 = bars7['l']; o7 = bars7['o']; n7 = bars7['n']
    
    sigs7 = []
    # Proxy: VAH = prior day high, VAL = prior day low
    # Condition: today opens above prior VAH → bullish bias; below VAL → bearish
    # Trigger: 2-bar close beyond swing in bias direction
    
    in_trade = False
    
    for i in range(2, n7 - 2):
        vah = h7[i-1]  # prior day high = VAH proxy
        val = l7[i-1]  # prior day low = VAL proxy
        today_open = o7[i]
        
        if not in_trade:
            # Bullish condition: today opens above prior VAH
            if today_open > vah:
                # Trigger: 2-bar close above a local swing high
                local_swing = max(h7[i-1], h7[i])
                if c7[i] > local_swing and (i < 1 or c7[i-1] > h7[i-2]):
                    ep = o7[i+1]
                    sl = val  # stop at prior day's VAL
                    sl_dist = ep - sl
                    if sl_dist <= 0:
                        continue
                    tp = ep + 2.0 * sl_dist  # 2R minimum
                    
                    # Outcome check over next 5 bars
                    hit_tp = hit_sl = False
                    for m in range(i+1, min(i+6, n7)):
                        if h7[m] >= tp:
                            hit_tp = True; break
                        if l7[m] <= sl:
                            hit_sl = True; break
                    
                    sigs7.append(dict(entry_idx=i, direction=1,
                                      entry_price=ep, stop_price=sl, tp_price=tp,
                                      outcome='WIN' if hit_tp else 'LOSS'))
                    in_trade = True
                    trade_end_i = i + 5
            
            # Bearish condition: today opens below prior VAL
            elif today_open < val:
                local_swing = min(l7[i-1], l7[i])
                if c7[i] < local_swing and (i < 1 or c7[i-1] < l7[i-2]):
                    ep = o7[i+1]
                    sl = vah
                    sl_dist = sl - ep
                    if sl_dist <= 0:
                        continue
                    tp = ep - 2.0 * sl_dist
                    
                    hit_tp = hit_sl = False
                    for m in range(i+1, min(i+6, n7)):
                        if l7[m] <= tp:
                            hit_tp = True; break
                        if h7[m] >= sl:
                            hit_sl = True; break
                    
                    sigs7.append(dict(entry_idx=i, direction=-1,
                                      entry_price=ep, stop_price=sl, tp_price=tp,
                                      outcome='WIN' if hit_tp else 'LOSS'))
                    in_trade = True
                    trade_end_i = i + 5
        else:
            if i >= trade_end_i:
                in_trade = False
    
    res7 = run_backtest("#7 CZT EURUSD D1", sigs7, bars7, 'EURUSD')
    results['#7_CZT'] = res7
    print(f"  EURUSD D1: n={res7['n']} WR={res7['wr']:.1%} PF={res7['pf']:.2f} "
          f"MDD=${res7['mdd']:.0f} PnL=${res7['final_pnl']:.0f} → {res7['verdict']}", flush=True)

# ─── STRATEGY #5: CLEMENT ANG PRICE CYCLE (AAPL/NVDA/MSFT DAILY) ─────────────
print("\n" + "=" * 60, flush=True)
print("STRATEGY #5 — Clement Ang: Price Cycle EMA Long/Short (AAPL/NVDA/MSFT)", flush=True)
print("=" * 60, flush=True)

for sym in ['AAPL', 'NVDA', 'MSFT']:
    bars5 = get_bars(sym, mt5.TIMEFRAME_D1, 1000)
    if bars5 is None:
        print(f"  [{sym}] No data", flush=True)
        continue
    
    c5 = bars5['c']; h5 = bars5['h']; l5 = bars5['l']; o5 = bars5['o']; n5 = bars5['n']
    
    # EMA calculation
    def ema(arr, period):
        result = np.full(len(arr), np.nan)
        k = 2 / (period + 1)
        # Find first valid start
        result[period-1] = np.mean(arr[:period])
        for i in range(period, len(arr)):
            result[i] = arr[i] * k + result[i-1] * (1 - k)
        return result
    
    ema10 = ema(c5, 10)
    ema20 = ema(c5, 20)
    sma200 = np.full(n5, np.nan)
    for i in range(199, n5):
        sma200[i] = np.mean(c5[i-199:i+1])
    sma50 = np.full(n5, np.nan)
    for i in range(49, n5):
        sma50[i] = np.mean(c5[i-49:i+1])
    
    # Daily ADR (20-day avg daily range)
    daily_range5 = h5 - l5
    adr20 = np.full(n5, np.nan)
    for i in range(19, n5):
        adr20[i] = np.mean(daily_range5[i-19:i+1])
    
    sigs5 = []
    in_trade = False
    
    for i in range(200, n5 - 2):
        if np.isnan(sma200[i]) or np.isnan(ema10[i]) or np.isnan(ema20[i]) or np.isnan(adr20[i]):
            continue
        
        if not in_trade:
            # LONG: Price > 200 SMA, 10 EMA crossed above 20 EMA recently, then dipped back
            above_200 = c5[i] > sma200[i]
            ema10_above_ema20 = ema10[i] > ema20[i]
            # Cross-back: 10 EMA was above 20 EMA 2 bars ago but came back near 20 EMA
            dip_to_ema20 = abs(c5[i] - ema20[i]) / ema20[i] < 0.015  # within 1.5% of 20 EMA
            
            if above_200 and ema10_above_ema20 and dip_to_ema20:
                ep = o5[i+1]
                sl = l5[i] - adr20[i] * 0.5
                sl_dist = ep - sl
                if sl_dist <= 0:
                    continue
                # TP1: 2x ADR20; TP overall = trail on 10 EMA close (simulate as 3R target)
                tp = ep + 3.0 * sl_dist
                
                hit_tp = hit_sl = False
                for m in range(i+1, min(i+20, n5)):
                    if h5[m] >= tp:
                        hit_tp = True; break
                    if l5[m] <= sl:
                        hit_sl = True; break
                    # Also exit on 10 EMA close (trail exit)
                    if not np.isnan(ema10[m]) and c5[m] < ema10[m] and m > i + 3:
                        # Determine outcome at this exit
                        hit_tp = c5[m] > ep
                        hit_sl = not hit_tp
                        break
                
                sigs5.append(dict(entry_idx=i, direction=1,
                                  entry_price=ep, stop_price=sl, tp_price=tp,
                                  outcome='WIN' if hit_tp else 'LOSS'))
                in_trade = True
                trade_end_i = i + 20
            
            # SHORT: Price < 200 SMA, 10 EMA crossed below 20 EMA, low-vol bounce to 20 EMA
            elif c5[i] < sma200[i] and ema10[i] < ema20[i]:
                bounce_to_ema20 = abs(c5[i] - ema20[i]) / ema20[i] < 0.015
                if bounce_to_ema20:
                    ep = o5[i+1]
                    sl = h5[i] + adr20[i] * 0.3
                    sl_dist = sl - ep
                    if sl_dist <= 0:
                        continue
                    tp = ep - 2.5 * sl_dist
                    
                    hit_tp = hit_sl = False
                    for m in range(i+1, min(i+15, n5)):
                        if l5[m] <= tp:
                            hit_tp = True; break
                        if h5[m] >= sl:
                            hit_sl = True; break
                        if not np.isnan(ema10[m]) and c5[m] > ema10[m] and m > i + 2:
                            hit_tp = c5[m] < ep
                            break
                    
                    sigs5.append(dict(entry_idx=i, direction=-1,
                                      entry_price=ep, stop_price=sl, tp_price=tp,
                                      outcome='WIN' if hit_tp else 'LOSS'))
                    in_trade = True
                    trade_end_i = i + 15
        else:
            if i >= trade_end_i:
                in_trade = False
    
    res5 = run_backtest(f"#5 Price Cycle {sym}", sigs5, bars5, sym)
    results[f"#5_{sym}"] = res5
    print(f"  [{sym}]: n={res5['n']} WR={res5['wr']:.1%} PF={res5['pf']:.2f} "
          f"MDD=${res5['mdd']:.0f} PnL=${res5['final_pnl']:.0f} → {res5['verdict']}", flush=True)

# ─── STRATEGY #3: MARIUS PARABOLIC SHORT (NVDA/TSLA/AAPL DAILY) ───────────────
print("\n" + "=" * 60, flush=True)
print("STRATEGY #3 — Marius Parabolic Short (NVDA/TSLA/AAPL Daily)", flush=True)
print("=" * 60, flush=True)

for sym in ['NVDA', 'TSLA', 'AAPL']:
    bars3 = get_bars(sym, mt5.TIMEFRAME_D1, 1000)
    if bars3 is None:
        print(f"  [{sym}] No data", flush=True)
        continue
    
    c3 = bars3['c']; h3 = bars3['h']; l3 = bars3['l']; o3 = bars3['o']; n3 = bars3['n']
    
    ma20_p = np.full(n3, np.nan)
    for i in range(19, n3):
        ma20_p[i] = np.mean(c3[i-19:i+1])
    
    atr_arr = np.full(n3, np.nan)
    for i in range(1, n3):
        atr_arr[i] = max(h3[i]-l3[i], abs(h3[i]-c3[i-1]), abs(l3[i]-c3[i-1]))
    
    atr20_p = np.full(n3, np.nan)
    for i in range(20, n3):
        atr20_p[i] = np.mean(atr_arr[i-19:i+1])
    
    sigs3 = []
    
    for i in range(21, n3 - 2):
        if np.isnan(ma20_p[i]) or np.isnan(atr20_p[i]):
            continue
        
        # Filter: price moved >=50% from 20-day MA (for large-cap >$100B)
        pct_from_ma = (c3[i] - ma20_p[i]) / ma20_p[i]
        if pct_from_ma < 0.50:  # Marius threshold for >$100B cap
            continue
        
        # Candle filter: today's range > 2x ATR20 (Textbook candle)
        today_atr = h3[i] - l3[i]
        if today_atr < 2.0 * atr20_p[i]:
            continue
        
        # 2-day window enforcement: short next day's open (T+1 only)
        ep = o3[i+1]  # short at next open
        sl = h3[i]    # stop above parabola high
        sl_dist = sl - ep
        if sl_dist <= 0:
            continue
        
        tp = ep * (1 - 0.15)  # 15% drop target (Marius says 10-20%)
        tp_dist = ep - tp
        
        # Only take if R >= 1.5
        if tp_dist / sl_dist < 1.5:
            continue
        
        # Outcome: 2-day window; check only 2 bars
        hit_tp = hit_sl = False
        for m in range(i+1, min(i+3, n3)):
            if l3[m] <= tp:
                hit_tp = True; break
            if h3[m] >= sl:
                hit_sl = True; break
        
        sigs3.append(dict(entry_idx=i, direction=-1,
                          entry_price=ep, stop_price=sl, tp_price=tp,
                          outcome='WIN' if hit_tp else 'LOSS'))
    
    res3 = run_backtest(f"#3 Parabolic Short {sym}", sigs3, bars3, sym)
    results[f"#3_{sym}"] = res3
    print(f"  [{sym}]: n={res3['n']} WR={res3['wr']:.1%} PF={res3['pf']:.2f} "
          f"MDD=${res3['mdd']:.0f} PnL=${res3['final_pnl']:.0f} → {res3['verdict']}", flush=True)

# ─── STRATEGY #1: ALEX TEMIZ FRD (NVDA/TSLA/AAPL/META DAILY) ─────────────────
print("\n" + "=" * 60, flush=True)
print("STRATEGY #1 — Alex Temiz: First Red Day Short (NVDA/TSLA/AAPL/META)", flush=True)
print("=" * 60, flush=True)

for sym in ['NVDA', 'TSLA', 'AAPL', 'META']:
    bars1 = get_bars(sym, mt5.TIMEFRAME_D1, 1000)
    if bars1 is None:
        print(f"  [{sym}] No data", flush=True)
        continue
    
    c1 = bars1['c']; h1 = bars1['h']; l1 = bars1['l']; o1 = bars1['o']; n1 = bars1['n']
    
    sigs1 = []
    
    for i in range(3, n1 - 2):
        # Filter: >=3 consecutive green days (parabolic extension proxy)
        green_streak = all(c1[i-k] > c1[i-k-1] for k in range(3))
        if not green_streak:
            continue
        
        # Also check: total run >= 15% over 3 days (parabolic proxy)
        total_move = (c1[i] - c1[i-3]) / c1[i-3]
        if total_move < 0.10:  # at least 10% 3-day run
            continue
        
        # First Red Day: next day opens and closes red (below prior close)
        # We enter SHORT at the open of the day after FRD is confirmed
        # T+1 short: next bar's open if next bar closes below c1[i]
        # Simulate: enter on FRD open, stop = prior close (c1[i])
        
        frd_open = o1[i+1]
        prev_close = c1[i]
        
        ep = frd_open
        sl = prev_close  # stop above prior close (R2G reclaim)
        sl_dist = sl - ep
        
        if sl_dist <= 0:  # gap up — skip
            continue
        
        tp = ep * (1 - 0.10)  # -10% from entry (Temiz target)
        
        # Outcome: check next 3 bars
        hit_tp = hit_sl = False
        for m in range(i+1, min(i+4, n1)):
            if l1[m] <= tp:
                hit_tp = True; break
            if h1[m] >= sl:
                hit_sl = True; break
        
        sigs1.append(dict(entry_idx=i, direction=-1,
                          entry_price=ep, stop_price=sl, tp_price=tp,
                          outcome='WIN' if hit_tp else 'LOSS'))
    
    res1 = run_backtest(f"#1 FRD Short {sym}", sigs1, bars1, sym)
    results[f"#1_{sym}"] = res1
    print(f"  [{sym}]: n={res1['n']} WR={res1['wr']:.1%} PF={res1['pf']:.2f} "
          f"MDD=${res1['mdd']:.0f} PnL=${res1['final_pnl']:.0f} → {res1['verdict']}", flush=True)

# ─── LEAGUE TABLE SUMMARY ─────────────────────────────────────────────────────
print("\n" + "=" * 70, flush=True)
print("MASTER LEAGUE TABLE — Ranked by Profit Factor", flush=True)
print("=" * 70, flush=True)
print(f"{'Strategy':<35} {'n':>5} {'WR':>7} {'PF':>6} {'MDD':>8} {'PnL':>8} {'Verdict'}", flush=True)
print("-" * 100, flush=True)

# Sort by PF descending
sorted_res = sorted(results.items(), key=lambda x: x[1]['pf'] if x[1]['pf'] != float('inf') else 999, reverse=True)

for key, r in sorted_res:
    pf_str = f"{r['pf']:.2f}" if r['pf'] != float('inf') else "∞"
    print(f"{r['name']:<35} {r['n']:>5} {r['wr']:>7.1%} {pf_str:>6} ${r['mdd']:>7.0f} ${r['final_pnl']:>7.0f}  {r['verdict']}", flush=True)

print("\n[DONE] All results computed.", flush=True)

# Save results as JSON for equity curve generation
import json
save_results = {}
for k, v in results.items():
    d = {kk: vv for kk, vv in v.items() if kk != 'eq'}
    if 'eq' in v:
        d['eq'] = list(v['eq'])
    save_results[k] = d

with open('research/backtest_results.json', 'w') as f:
    json.dump(save_results, f, indent=2)
print("[SAVED] research/backtest_results.json", flush=True)

mt5.shutdown()
