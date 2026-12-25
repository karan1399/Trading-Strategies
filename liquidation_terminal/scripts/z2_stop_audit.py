"""Offline Z2 audit. No terminal connection, engine construction or database writes."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import duckdb
import numpy as np
import pandas as pd
from scipy.optimize import minimize
from scipy.special import expit, betaln
from scipy.stats import beta, binomtest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from liquidation_terminal.engine import liq_z2_tracker as tracker
from liquidation_terminal.engine.z2_scores import score_z2_batch
from liquidation_terminal.scripts import z2_multiclass_research as research
from liquidation_terminal.server.inhouse_liq_engine import _enrich_orderflow_features

REPORT = ROOT / 'liquidation_terminal/reports'
BASE = REPORT / 'z2_stop_audit_2026-12-17'
WAREHOUSE = ROOT / 'data/orderflow_liq_db'
DAY = 86400
BAR = 1800
SEED = 12198074
PATHS = 10000
START, VALID, TEST, END = [int(pd.Timestamp(date, tz='UTC').timestamp()) for date in
                           ('2026-10-19', '2026-11-09', '2026-11-19', '2026-11-30')]
SPLITS = {'IS': (START, VALID), 'VAL': (VALID, TEST), 'OOS': (TEST, END)}
NY = ZoneInfo('America/New_York')


def iso(stamp):
    return datetime.fromtimestamp(int(stamp), timezone.utc).isoformat() if stamp else None


def session(stamp):
    local = datetime.fromtimestamp(int(stamp), NY)
    minutes = local.hour * 60 + local.minute
    if local.weekday() < 5:
        if 570 <= minutes < 660:
            return 'NY open'
        if 900 <= minutes < 960:
            return 'NY preclose'
        if 660 <= minutes < 900:
            return 'NY mid'
    hour = stamp % DAY / 3600
    return 'Asia' if hour < 7 else 'London' if hour < 14.5 else 'Other'


def snapshot():
    connection = sqlite3.connect((ROOT / 'engine/data/live_trades.db').as_uri() + '?mode=ro', uri=True)
    connection.row_factory = sqlite3.Row
    connection.execute('PRAGMA query_only=ON')
    connection.execute('BEGIN')
    state = {key: json.loads(val) for key, val in connection.execute(
        "SELECT key,value_json FROM kv_state WHERE key IN ('latest_snapshot','mt5_live_book','live_account_epoch')")}
    snap = state['latest_snapshot']
    entry_logs = [dict(row) for row in connection.execute(
        "SELECT ts,event_type,sym,payload_json FROM trading_logs WHERE event_type IN ('ENTRY','GUI_BID_SL_ALERT','LOGICAL_SL_CLOSE') ORDER BY ts")]
    trades = [dict(row) for row in connection.execute("""SELECT id,mode,status,sym,side,opened_ts,filled_ts,closed_ts,
        confirm_bar_at,spike_at,z_score,liq_usd,closed_atr,entry_price,orig_sl_price,tp_price,risk_usd,lots,exit_price,
        realized_pnl_usd,unrealized_pnl_usd,realized_r,max_r,mae_r,est_cost_usd,exit_reason,sudo_tp_hit,ticket,notes
        FROM trades WHERE mode='LIVE' OR trail_rule='Z2' ORDER BY id""")]
    connection.close()
    counts=Counter(row['status'] for row in trades)
    live_keys={(row['sym'],row['side'],row['confirm_bar_at']) for row in trades if row['mode']=='LIVE'}
    trades=[row for row in trades if row['status'] not in ('DRY_ARCHIVED','DRY_CAPPED') or
            (row['sym'],row['side'],row['confirm_bar_at']) in live_keys]
    return dict(at=snap['updated_at'], account=snap['mt5_status'], book=state['mt5_live_book'],counts=counts,
                epoch=state['live_account_epoch'], positions=snap['open_positions'], pending=snap['pending_orders'],
                trades=trades, logs=entry_logs)


def warehouse(symbol, frame):
    path = WAREHOUSE / f'{symbol}_{frame}.parquet'
    duration = {'m15': 900, 'm30': BAR, 'h4': 14400}[frame]
    extra = '' if frame != 'm30' else ',qvol,tbv_qvol,real_long_liq_usd,real_short_liq_usd,top_ls,fr_o,oi_observed_ts,oi_coin'
    data = duckdb.sql(f"""SELECT ts,o,h,l,c {extra} FROM read_parquet('{path.as_posix()}')
        WHERE is_closed AND observed_minutes={duration//60} AND close_ts=ts+{duration}
        AND l>0 AND l<=least(o,c) AND h>=greatest(o,c) ORDER BY ts""").df()
    assert data.ts.is_unique and (data.ts % duration == 0).all()
    return data.set_index('ts')


def rsi(close):
    delta = close.diff()
    return 100 * delta.clip(lower=0).rolling(14).sum() / delta.abs().rolling(14).sum().replace(0, np.nan)


def features(bars, trend):
    records = bars.rename(columns={'tbv_qvol': 'taker_buy_qvol'}).to_dict('records')
    _, atr, vwz, _, _ = _enrich_orderflow_features(records)
    bars['atr'] = atr
    bars['vwz'] = vwz
    bars['atr_pct'] = bars.atr / bars.c * 100
    bars['atr_rank'] = bars.atr_pct.rolling(288).rank(pct=True)
    bars['gk'] = (0.5*np.log(bars.h/bars.l)**2 - (2*np.log(bars.c/bars.o)**2)*(np.log(2)-0.5)).rolling(14).mean().rolling(288).rank(pct=True)
    bars['rsi30'] = rsi(bars.c)
    bars['rsi60'] = rsi(bars.loc[bars.index%3600 == BAR, 'c']).reindex(bars.index, method='ffill')
    bars['flow'] = (2*bars.tbv_qvol-bars.qvol).rolling(4).sum()/bars.qvol.rolling(4).sum()
    bars['oi'] = bars.oi_coin.where(bars.oi_observed_ts <= bars.index+BAR).pct_change(fill_method=None)
    bars['ret'] = np.log(bars.c).diff().where(bars.index.to_series().diff() == BAR)
    ema = pd.DataFrame(tracker._ema_trend_series_89(trend, int(bars.index.max())+BAR)).set_index('closeAt').ema
    bars['ema'] = ema.reindex(bars.index+BAR, method='ffill').to_numpy()
    bars['slope'] = ema.diff().reindex(bars.index+BAR, method='ffill').to_numpy()/bars.atr
    bars['dev'] = (bars.c-bars.ema)/bars.atr
    bars['dev_z'] = bars.dev / bars.dev.rolling(288).std()
    bars['range_atr'] = (bars.h-bars.l)/bars.atr
    bars['body_atr'] = abs(bars.c-bars.o)/bars.atr
    bars['clv'] = (bars.c-bars.l)/(bars.h-bars.l).replace(0,np.nan)
    return bars


def half_life(bars, stamp):
    sample = bars.loc[stamp-95*BAR:stamp, 'c']
    if len(sample) != 96:
        return None
    prices = np.log(sample.to_numpy())
    lagged = prices[:-1] - prices[:-1].mean()
    coeff = (lagged @ prices[1:]) / (lagged @ lagged) if lagged @ lagged > 0 else 0
    return -math.log(2)/math.log(coeff) if 0 < coeff < 1 else None


def load_data():
    frames, micro, signals, inventory, early = {}, {}, [], {}, []
    for path in sorted(WAREHOUSE.glob('*_m30.parquet')):
        symbol = path.stem.split('_')[0]
        bars = warehouse(symbol,'m30')
        observed = bars.real_long_liq_usd.ge(0) & bars.real_short_liq_usd.ge(0)
        inventory[symbol] = dict(first=iso(bars.index.min()), last_close=iso(bars.index.max()+BAR),
                                 eligible_rows=len(bars), paired_estimates=int(observed.sum()),
                                 publication_timestamp='liqAvailableAt' in duckdb.read_parquet(str(path)).columns)
        if not observed.any():
            bars=bars.loc[START:]
        trend = warehouse(symbol,'h4').reset_index().rename(columns={'ts':'time','c':'close','h':'high','l':'low'}).to_dict('records')
        frames[symbol] = features(bars,trend)
        if not observed.any():
            continue
        micro[symbol] = warehouse(symbol,'m15')
        rows = []
        for row in bars.loc[observed].itertuples():
            rows.append(dict(time=int(row.Index),open=row.o, high=row.h, low=row.l,close=row.c,atr=row.atr,
                             qvol=row.qvol,bosQvol=row.qvol,vwz=row.vwz,topLs=row.top_ls,fr=row.fr_o,
                             liqSource='legend',synthShortLiqUsd=row.real_short_liq_usd,
                             synthLongLiqUsd=row.real_long_liq_usd,isClosed=True))
        assert all(second['time']-first['time']==BAR for first,second in zip(rows,rows[1:]))
        for row, score in zip(rows, score_z2_batch(rows)):
            row['strategyZ'] = score
            for side in ('long','short'):
                item = score.get(side)
                if item and item['eligible']:
                    bars.loc[row['time'],side] = item['z']
        def scan(cut, watches=False):
            result = tracker.scan_candles_z2_state(symbol, [row for row in rows if row['time']+BAR<=cut],
                [row for row in trend if row['time']+14400<=cut], cut, narrative_bias='MIXED',
                markov_bidir=True, allow_sqz=False, tail_is_forming=False)
            if watches:
                return result['watches']
            return [(sig['confirmedAt'], sig['side'],sig['spikeAt'],sig['zScore']) for sig in result['signals']]
        for row in rows:
            cut=row['time']+BAR
            if cut+900>=END or cut not in micro[symbol].index:
                continue
            close=micro[symbol].at[cut,'c']
            for side,sign,edge in [('short',-1,row['low']),('long',1,row['high'])]:
                score=row['strategyZ'].get(side)
                if sign*(close-edge)<=0 or not score or not score['eligible'] or score['z']<=tracker.Z2_MIN_Z_BY_SIDE[side]:
                    continue
                for watch in scan(cut,True):
                    if watch['spikeAt']!=row['time'] or watch['side']!=side:
                        continue
                    allowed=tracker._markov_entry_gate_and_mult(symbol,side,True,True,watch['markovState'],row['topLs'])[0]
                    if allowed and sign*(close-watch['ema233'])>0:
                        early.append(dict(sym=symbol,side=side,stamp=cut+900,spike=row['time'],z=watch['zScore'],
                                          sign=sign,atr=row['atr'],ref=close,asset=research.asset_class(symbol),
                                          expansion=row['high']-row['low'],session=session(cut+900)))
        full = scan(END)
        for cut in (VALID, TEST):
            prefix=[row for row in rows if row['time']+BAR<=cut]
            assert score_z2_batch(prefix)==[row['strategyZ'] for row in prefix]
            assert scan(cut) == [item for item in full if item[0]<=cut]
        for stamp,side,spike,zscore in full:
            if START <= stamp < END:
                signals.append(dict(sym=symbol,side=side,stamp=stamp,spike=spike,z=zscore))
        inventory[symbol]['signals'] = len(full)
    def ordered(items):
        return sorted(items,key=lambda signal:(signal['stamp'],-signal['z'],signal['sym']))
    for signal in early:
        stamp=signal['stamp']
        end=next(upper for lower,upper in SPLITS.values() if lower<=stamp<upper)
        signal['path']=micro[signal['sym']].loc[stamp:end-900,['o','h','l','c']].to_numpy()
        assert len(signal['path'])==(end-stamp)//900
    return frames, micro,ordered(signals),inventory,ordered(early)


def summary(values):
    array = np.asarray(values, float)
    if not array.size:
        return {'n': 0}
    loss = -array[array<0].sum()
    return dict(n=array.size, wins=int((array>0).sum()), wr=(array>0).mean(), total=array.sum(),
                mean=array.mean(), pf=array[array>0].sum()/loss if loss else None)


def classify(mfe, elapsed):
    if mfe >= 2:
        return 'round trip >=2'
    if mfe >= 1.25:
        return 'round trip 1.25-2'
    if mfe >= 1:
        return 'round trip 1-1.25'
    if mfe >= .25:
        return 'noise candidate .25-1'
    if elapsed is None or elapsed < 0:
        return 'low MFE, time unknown'
    return 'immediate' if elapsed<=2*BAR else 'delayed low MFE'


def breakdown(rows, key):
    output = {}
    for name in sorted({row[key] for row in rows}):
        group = [row for row in rows if row[key]==name]
        losses = [row for row in group if row['realized_pnl_usd']<0]
        def median(field):
            observed = [row[field] for row in losses if row.get(field) is not None]
            return np.median(observed) if observed else None
        output[name] = dict(**summary([row['realized_pnl_usd'] for row in group]),
            losses=len(losses), round_trips=sum(row['max_r']>=1 for row in losses),
            cost=sum(row['est_cost_usd'] for row in group), tails=sum(row['realized_r'] < -1 for row in losses),
            net=[summary([row['realized_pnl_usd']-mult*row['est_cost_usd'] for row in group]) for mult in (1,2)],
            loss_medians={field:median(field) for field in ('z_score','max_r','mae_r','atr_pct','body_atr','range_atr','dev','ou','shelf_atr')})
    return output


def shrink(dry):
    def fit(rows):
        counts = Counter(row['sym'] for row in rows)
        wins = Counter(row['sym'] for row in rows if row['realized_pnl_usd']>0)
        hits = np.array([wins[sym] for sym in counts])
        misses = np.array(list(counts.values()))-hits
        def objective(logs):
            alpha, decay = np.exp(logs)
            return -np.sum(betaln(alpha+hits,decay+misses)-betaln(alpha,decay))
        fit_result = minimize(objective,[0.,0.],bounds=[(-5,6)]*2)
        assert fit_result.success
        return np.exp(fit_result.x)
    pooled = fit(dry)
    priors, output = {}, {}
    for group in sorted({row['asset'] for row in dry}):
        subset = [row for row in dry if row['asset']==group]
        priors[group] = fit(subset) if len({row['sym'] for row in subset})>=5 else pooled
    for symbol in sorted({row['sym'] for row in dry}):
        rows = sorted((row for row in dry if row['sym']==symbol),key=lambda row:row['closed_ts'])
        alpha, decay = priors[rows[0]['asset']]
        count = len(rows)
        wins = sum(row['realized_pnl_usd']>0 for row in rows)
        cost = np.mean([row['est_cost_usd']/row['risk_usd'] for row in rows])
        posterior = beta(alpha+wins,decay+count-wins)
        net = np.array([row['realized_r']-2*row['est_cost_usd']/row['risk_usd'] for row in rows])
        output[symbol] = dict(n=count,wins=wins,prior=[alpha,decay],posterior_wr=posterior.mean(),
            ci=posterior.interval(.95),posterior_ev_2x=4.5*posterior.mean()-1-2*cost,
            p=binomtest(wins,count,1/4.5,alternative='less').pvalue,
            dsr_2x=research.deflated_sharpe_ratio(net,len({row['sym'] for row in dry})) if count>=5 and net.std()>0 else None)
    adjusted = research.benjamini_hochberg({key:row['p'] for key,row in output.items()})
    for key in output:
        output[key]['q'] = adjusted[key]
    return output


def forensics(raw,frames):
    logs = {payload['ticket']:payload for log in raw['logs'] if log['event_type']=='ENTRY'
            for payload in [json.loads(log['payload_json'])]}
    cohort = [dict(row) for row in raw['trades'] if row['status'] in ('CLOSED','DRY_CLOSED')]
    for row in cohort:
        live = row['mode']=='LIVE'
        signed = 1 if row['side']=='long' else -1
        entry = row['entry_price']
        risk = abs(row['orig_sl_price']-entry)
        confirm = row['confirm_bar_at']
        row.update(open_utc=iso(row['opened_ts']), close_raw=iso(row['closed_ts']),session=session(row['opened_ts']),
                   asset=research.asset_class(row['sym']), spread_at_fill=None,slippage=None,
                   excess_loss_usd=max(0,-row['realized_pnl_usd']-row['risk_usd']),
                   atr_pct=100*row['closed_atr']/entry, path='unavailable',vol='unknown',ou_state='unknown',
                   stop_price_r=signed*(row['exit_price']-entry)/risk if row['exit_price'] else None)
        elapsed = row['closed_ts']-row['opened_ts']
        if live:
            row['phase'] = 'current' if row['opened_ts']>=raw['epoch']['ts'] else 'prior'
            elapsed = elapsed-7200 if row['phase']=='current' else None
            order = logs.get(row['ticket'],{})
            server = order.get('sl')
            matches = [other for other in raw['trades'] if other['mode']=='DRY' and other['sym']==row['sym']
                       and other['side']==row['side'] and other['confirm_bar_at']==confirm]
            row.update(server=server,exit_minus_server_adverse=signed*(server-row['exit_price']) if server else None,
                       server_r=signed*(server-entry)/risk if server else None,
                       signal_to_log_s=row['opened_ts']-confirm-BAR, paired_dry_ids=[other['id'] for other in matches],
                       signed_basis_bps=signed*(entry/matches[-1]['entry_price']-1)*10000 if matches else None)
            if 'z=' in row['notes']:
                row['z_score']=float(row['notes'].split('z=')[1].split()[0])
        row['duration_sec_est']=elapsed
        row['archetype']=classify(row['max_r'],elapsed) if row['realized_pnl_usd']<0 else 'win'
        bars=frames.get(row['sym'])
        if bars is None or confirm not in bars.index or live:
            continue
        bos=bars.loc[confirm]
        if abs(bos.c/entry-1)>1e-6:
            row['path']='close mismatch'
            continue
        lifetime=half_life(bars,confirm)
        row.update(path='BOS match only',body_atr=bos.body_atr,range_atr=bos.range_atr,dev=bos.dev,
                   ou=lifetime, ou_state='unstable' if lifetime is None else 'fast' if lifetime<=12 else 'slow',
                   vol='expanding' if bos.atr_rank>=.5 else 'compressed')
        spike=row['spike_at']
        if spike not in bars.index:
            continue
        wick=bars.at[spike,'l' if signed>0 else 'h']
        shelf=min(wick,bos.l) if signed>0 else max(wick,bos.h)
        row.update(shelf_atr=signed*(entry-shelf)/bos.atr,wick_atr=signed*(entry-wick)/bos.atr)
        end=row['closed_ts']
        path=bars.loc[confirm+BAR:end-BAR]
        if path.empty or len(path)*BAR!=end-confirm-BAR:
            continue
        adverse=path.l if signed>0 else path.h
        favorable=path.h if signed>0 else path.l
        stopped=signed*(adverse-row['orig_sl_price'])<=0
        reached=signed*(favorable-row['tp_price'])>=0
        if not (stopped|reached).iloc[:-1].any() and stopped.iloc[-1] and row['realized_r']<0:
            row['path']='SL replay'
            row['pre_stop_mfe']=max(0.,(signed*(favorable.iloc[:-1]-entry)/risk).max())
            row['penetration_atr']=signed*(shelf-adverse.iloc[-1])/bos.atr
            after=bars.loc[end:end+15*BAR]
            if len(after)==16:
                row['resumed_8h']=bool((signed*((after.h if signed>0 else after.l)-entry)>=risk).any())
        elif row['realized_r']<0:
            row['path']='SL mismatch'
    groups={}
    for mode in ('DRY','LIVE'):
        rows=[row for row in cohort if row['mode']==mode]
        groups[mode]={key:breakdown(rows,key) for key in ('mode','session','asset','archetype','sym','vol','ou_state','path')}
    dry=[row for row in cohort if row['mode']=='DRY']
    return dict(rows=cohort,groups=groups,eb=shrink(dry),counts=raw['counts'],
                round_trips={str(level):sum(row['max_r']>=level and row['realized_r']<0 for row in dry) for level in (1,1.25,2)},
                open_dry=sum(row['unrealized_pnl_usd'] for row in raw['trades'] if row['status']=='DRY_OPEN'))


RULES={
    'bracket':{}, 'retest25':dict(retrace=.25,ttl=4), 'retest382':dict(retrace=.382,ttl=4),
    'retest50':dict(retrace=.50,ttl=4), 'retest8h':dict(retrace=.382,ttl=16),
    'shelf':dict(buffer=.4), 'anti_chase':dict(max_range=1.5), 'micro':dict(micro=True),
    'stagnation':dict(wait=8,progress=.5), 'be1':dict(trigger=1.,lock=0.),
    'be125':dict(trigger=1.25,lock=.05), 'partial':dict(trigger=1.25,scale=.5,opposing=2.),
    'meta':dict(penalty=10.,cut=.25), 'kelly':dict(penalty=10.,fraction=.5),
    'unbucketed':dict(static=False), 'corr':dict(static=False,rho=.7), 'overlay':dict(static=True,rho=.7),
    'avoid_open':dict(avoid='NY open'), 'avoid_close':dict(avoid='NY preclose'), 'early15':dict(early=True)}


def variants():
    result=dict(RULES)
    for name, rule in RULES.items():
        for key,value in rule.items():
            if type(value) not in (float,int) or not value:
                continue
            for factor in (.8,1.2):
                setting=round(value*factor) if type(value)==int else value*factor
                result[f'{name}:{key}*{factor}']={**rule,key:setting}
    return result


def prepare(signals,frames,micro):
    for signal in signals:
        symbol,stamp=signal['sym'],signal['stamp']
        bars=frames[symbol]
        bos=bars.loc[stamp-BAR]
        spike=bars.loc[signal['spike']]
        sign=1 if signal['side']=='long' else -1
        prior=bars.loc[signal['spike']-BAR]
        lagged=[frames[lead].loc[stamp-2*BAR] for lead in ('BTC','ETH')]
        life=half_life(bars,stamp-BAR)
        vector=[signal['z'],np.log1p(spike.real_long_liq_usd)-np.log1p(spike.real_short_liq_usd),
                float(prior.get(signal['side'],0)>2),bos.body_atr,bos.range_atr,bos.clv,
                (min(bos.c,bos.o)-bos.l if sign>0 else bos.h-max(bos.c,bos.o))/(bos.h-bos.l),
                sign*bos.slope,sign*bos.dev_z,bos.rsi30,bos.rsi60,bos.gk,bos.atr_rank,bos.flow,
                *[value for lead in lagged for value in (lead.flow,lead.fr_o,lead.oi,np.sign(lead.ret)*np.sign(lead.oi))]]
        limit=next(end for begin,end in SPLITS.values() if begin<=stamp<end)
        path=micro[symbol].loc[stamp:limit-900]
        assert len(path)==(limit-stamp)//900
        signal.update(sign=sign,atr=bos.atr,ref=bos.c,extreme=bos.h if sign>0 else bos.l,
            width=bos.h-bos.l,body=bos.body_atr,expansion=bos.range_atr,ou=life,atr_rank=bos.atr_rank,
            shelf=min(bos.l,spike.l) if sign>0 else max(bos.h,spike.h),
            session=session(stamp),asset=research.asset_class(symbol),vector=vector,
            path=path[['o','h','l','c']].to_numpy(),
            opp=bars.loc[stamp:limit-BAR,'short' if sign>0 else 'long'].to_numpy())


def simulate(signal,rule):
    sign,ref,atr=signal['sign'],signal['ref'],signal['atr']
    bars=signal['path']
    if rule.get('avoid')==signal['session'] or signal['expansion']>rule.get('max_range',math.inf):
        return None
    first=0
    if rule.get('micro'):
        if sign*(bars[0,3]-signal['extreme'])<=0 or len(bars)<2:
            return None
        first=1
    entry=bars[first,0]
    if abs(entry-ref)>.75*2.25*atr:
        return None
    passive='retrace' in rule
    if passive:
        entry=ref-sign*rule['retrace']*signal['width']
        if sign*(bars[0,0]-entry)<=0:
            return None
        first=next((idx for idx,bar in enumerate(bars[:2*rule['ttl']]) if sign*((bar[2] if sign>0 else bar[1])-entry)<0),None)
        if first is None:
            return None
    distance=2.25*atr if 'buffer' not in rule else sign*(entry-signal['shelf'])+rule['buffer']*atr
    if distance<=0:
        return None
    cost=.001*entry/distance
    stop,best,worst,bank,remaining=-1.,0.,0.,0.,1.
    pending=None
    marks=[]
    landmarks=[]
    reason='boundary mark'
    for idx in range(first,len(bars)):
        opening,high,low,close=(bars[idx]-entry)*sign/distance
        adverse,favorable=min(low,high),max(low,high)
        if opening<=stop or opening>=3.5:
            value=min(opening,3.5)
            reason='gap' if opening<=stop else 'TP'
            marks.append((bank+remaining*value,bank+remaining*value))
            worst=min(worst,value)
            best=max(best,value)
            break
        if pending=='time':
            marks.append((opening,opening))
            reason='time'
            break
        if pending=='partial':
            bank=rule['scale']*opening
            remaining=1-rule['scale']
            pending=None
        worst=min(worst,max(stop,adverse))
        floor=bank+remaining*max(stop,adverse)
        if adverse<=stop:
            reason='SL' if stop<0 else 'lock'
            marks.append((floor,floor))
            break
        if not (passive and first==idx):
            best=max(best,min(3.5,favorable))
            if favorable>=3.5:
                reason='TP'
                marks.append((bank+remaining*3.5,floor))
                break
        marks.append((bank+remaining*close,floor))
        if idx%2==0:
            continue
        elapsed=(idx-first+1)//2
        if elapsed in (6,8,10,12):
            landmarks.append((elapsed,close,best))
        if elapsed>=rule.get('wait',math.inf) and best<rule['progress']:
            pending='time'
        if best>=rule.get('trigger',math.inf):
            if 'scale' in rule:
                if remaining==1 and signal['opp'][idx//2]>rule['opposing']:
                    pending='partial'
            else:
                stop=rule['lock']
    start=signal['stamp']+900*first
    return dict(start=start,end=start+900*len(marks),gross=marks[-1][0],cost=cost,reason=reason,
                mfe=best,mae=worst,marks=np.array(marks),landmarks=landmarks,entry=entry,distance=distance)


def walk_forward(signals,base,penalty):
    matrix=np.array([row['vector'] for row in signals],float)
    forecasts=[]
    for signal,features_now in zip(signals,matrix):
        asof=signal['stamp']
        eligible=[idx for idx,trade in enumerate(base) if trade and trade['end']<asof and trade['reason']!='boundary mark']
        targets=np.array([float(base[idx]['reason']=='TP') for idx in eligible])
        if len(eligible)<15 or len(set(targets))<2:
            forecasts.append(None)
            continue
        history=matrix[eligible]
        mean=np.nanmean(history,axis=0)
        scale=np.maximum(np.nanstd(history,axis=0),1e-9)
        design=np.column_stack([np.ones(len(history)),np.nan_to_num((history-mean)/scale)])
        def objective(weights):
            logits=design@weights
            gradient=design.T@(expit(logits)-targets)
            gradient[1:]+=penalty*weights[1:]
            return (np.logaddexp(0,logits)-targets*logits).sum()+penalty*sum(weights[1:]**2)/2,gradient
        fit=minimize(objective,np.zeros(design.shape[1]),jac=True,method='L-BFGS-B')
        assert fit.success
        forecasts.append(expit(np.r_[1.,np.nan_to_num((features_now-mean)/scale)]@fit.x))
    return forecasts


def signed_corr(left,right,frames):
    stamp=left['stamp']
    returns=pd.concat([frames[item['sym']].loc[stamp-240*BAR:stamp-BAR,'ret'] for item in (left,right)],axis=1).dropna()
    if len(returns)<60:
        return None
    return left['sign']*right['sign']*returns.corr().iloc[0,1]


def stationary(size,paths,horizon,block=3):
    rng=np.random.default_rng(SEED)
    indices=rng.integers(size,size=(paths,horizon))
    restart=rng.random((paths,horizon))<1/block
    for col in range(1,horizon):
        indices[:,col]=np.where(restart[:,col],indices[:,col],(indices[:,col-1]+1)%size)
    return indices


def ratio(numer,denom):
    return numer/denom if denom>1e-10 else None


def metrics(net,days,marks,lows,trials,bootstrap):
    daily=marks.reshape(days,-1).sum(axis=1)
    running=np.cumsum(marks)
    peaks=np.maximum.accumulate(np.r_[0,running])[:-1]
    stat=summary(net)
    ci=np.quantile(daily[bootstrap].mean(axis=1),[.025,.975])
    stat.update(sharpe=ratio(daily.mean(),daily.std(ddof=1)),
        sortino=ratio(daily.mean(),np.sqrt(np.mean(np.minimum(daily,0)**2))),
        hac=research.newey_west_hac_tstat(daily)[0] if daily.std()>1e-10 else None,
        dsr=research.deflated_sharpe_ratio(daily,trials) if daily.std()>1e-10 else None,
        day_ci_usd=ci,max_dd_usd=max(peaks-(np.r_[0,running[:-1]]+lows)),
        day_ev_usd=daily.mean(),net_tail=np.mean(net < -1-1e-9) if net.size else None)
    return stat


def scenario(tape,overall=500,block=3,start=5000.,daily_budget=150.):
    days=len(tape['close'])
    sample=stationary(days,PATHS,60,block)
    capital=np.full(PATHS,start,dtype=float)
    finished=np.zeros(PATHS,bool)
    worst=np.zeros(PATHS,int)
    streak=np.zeros(PATHS,int)
    hits={target:np.zeros(PATHS,int) for target in (200,500)}
    counts={target:np.zeros(PATHS,int) for target in hits}
    trades=np.zeros(PATHS,int)
    for col,draw in enumerate(sample.T,1):
        active=~finished
        trough=tape['floor'][draw]
        breach=active & ((trough<=-daily_budget) | (capital+trough<=5000-overall))
        capital+=np.where(breach,trough,np.where(active,tape['close'][draw],0))
        finished|=breach
        for outcomes in tape['outcomes'].T:
            selected=outcomes[draw]
            taken=active & (selected!=0)
            streak=np.where(taken,np.where(selected<0,streak+1,0),streak)
            worst=np.maximum(worst,streak)
            trades+=taken
        for target,first in hits.items():
            passed=(~finished) & (capital>=5000+target) & (first==0)
            first[passed]=col
            counts[target][passed]=trades[passed]
    losses=start-capital
    result=dict(var95=np.quantile(losses,.95),cvar99=np.sort(losses)[-PATHS//100:].mean(),
        breach60=finished.mean(),streak5=(worst>=5).mean(),max_streak=worst.max())
    for target,first in hits.items():
        passed=first>0
        result[str(target)]=dict(prob=passed.mean(),days=np.median(first[passed]) if passed.any() else None,
            closes=np.median(counts[target][passed]) if passed.any() else None)
    return result


def portfolio(signals,runs,rule,prob,frames,begin,end,cost_mult,capped):
    size=(end-begin)//900
    increments=np.zeros(size)
    adverse=np.zeros(size)
    occupied=[]
    executed=[]
    skipped=Counter()
    for idx,(signal,trade) in enumerate(zip(signals,runs)):
        stamp=signal['stamp']
        if not begin<=stamp<end:
            continue
        occupied=[item for item in occupied if item[0]>stamp]
        estimate=prob[idx]
        if 'cut' in rule and estimate is not None and estimate<rule['cut']:
            skipped['meta']+=1
            continue
        amount=20.
        if 'fraction' in rule and estimate is not None:
            friction=.001*signal['ref']/(2.25*signal['atr'])
            gain,loss=3.5-friction,1+friction
            edge=(estimate*gain-(1-estimate)*loss)/max(gain*loss,1e-9)
            amount=min(20.,20*np.clip(rule['fraction']*5000*edge/20,.5,1.5))
        if capped:
            if any(position['sym']==signal['sym'] for _,position,_ in occupied):
                skipped['duplicate']+=1
                continue
            committed=sum(held for _,_,held in occupied)
            cursor=(stamp-begin)//900
            today=increments[cursor//96*96:cursor].sum()
            if len(occupied)>=3 or committed+amount>min(50,150+min(today,0)):
                skipped['budget']+=1
                continue
            conflict=False
            for _,other,_ in occupied:
                same=signal['asset']==other['asset']
                if rule.get('static',True) and same:
                    conflict=True
                if 'rho' in rule:
                    rho=signed_corr(signal,other,frames)
                    if (same if rho is None else rho>=rule['rho']):
                        conflict=True
            if conflict:
                skipped['factor']+=1
                continue
        if trade is None:
            skipped['unfilled_or_filtered']+=1
            if 'ttl' in rule and signal['sign']*(signal['path'][0,0]-signal['ref'])+rule['retrace']*signal['width']>0:
                occupied.append((stamp+rule['ttl']*BAR,signal,amount))
            continue
        occupied.append((trade['end'],signal,amount))
        mark=trade['marks']*amount-trade['cost']*cost_mult*amount
        previous=np.r_[0,mark[:-1,0]]
        slot=slice((trade['start']-begin)//900,(trade['end']-begin)//900)
        increments[slot]+=mark[:,0]-previous
        adverse[slot]+=np.minimum(0,mark[:,1]-previous)
        executed.append((idx,trade['end'],mark[-1,0],amount,trade['gross'],trade['reason']))
    executed.sort(key=lambda item:item[1])
    days=(end-begin)//DAY
    exits=[[] for _ in range(days)]
    cash=np.zeros(days)
    for idx,closed,profit,amount,gross,reason in executed:
        if reason!='boundary mark':
            exits[(closed-1-begin)//DAY].append(-1 if reason in ('SL','gap') and gross<0 else 1)
            cash[(closed-1-begin)//DAY]+=profit
    outcomes=np.zeros((days,max(map(len,exits))),int)
    for index,events in enumerate(exits):
        outcomes[index,:len(events)]=events
    daily=increments.reshape(days,96)
    opening_float=np.r_[0,(daily.sum(axis=1)-cash).cumsum()[:-1]]
    floor=np.minimum(0,opening_float+np.min(daily.cumsum(axis=1)-daily+adverse.reshape(days,96),axis=1))
    net=np.array([item[2]/item[3] for item in executed])
    assert np.isclose(increments.sum(),sum(item[2] for item in executed))
    return dict(net=net,events=executed,skipped=skipped,marks=increments,lows=adverse,
                tape=dict(close=cash,floor=floor,outcomes=outcomes))


def run_study(regular,frames,equity,early):
    grid=variants()
    baseline=[simulate(signal,{}) for signal in regular]
    predictions={rule['penalty']:None for rule in grid.values() if 'penalty' in rule}
    for penalty in predictions:
        predictions[penalty]=walk_forward(regular,baseline,penalty)
    results={}
    benchmarks={}
    samplers={name:stationary((end-begin)//DAY,4000,(end-begin)//DAY) for name,(begin,end) in SPLITS.items()}
    for name,rule in grid.items():
        signals=early if rule.get('early') else regular
        reference=[simulate(signal,{}) for signal in early] if rule.get('early') else baseline
        runs=[simulate(signal,rule) for signal in signals]
        forecasts=predictions.get(rule.get('penalty'),[None]*len(signals))
        result={'rule':rule}
        for split,(begin,end) in SPLITS.items():
            split_ids={idx for idx,signal in enumerate(signals) if begin<=signal['stamp']<end}
            days=(end-begin)//DAY
            sample=samplers[split]
            for cost in (1,2):
                for capped in (False,True):
                    key=f'{split}_{cost}x_'+('book' if capped else 'single')
                    replay=portfolio(signals,runs,rule,forecasts,frames,begin,end,cost,capped)
                    stats=metrics(replay['net'],days,replay['marks'],replay['lows'],len(grid),sample)
                    events=replay['events']
                    daily=replay['marks'].reshape(days,96).sum(axis=1)
                    ids={item[0] for item in events}
                    if name=='bracket':
                        benchmarks[key]=daily
                    delta=daily-benchmarks[key]
                    closed=summary([item[2]/item[3] for item in events if item[5]!='boundary mark'])
                    stats.update(opportunities=len(split_ids),fill=ratio(len(events),len(split_ids)),closed=closed,
                        foregone_tp=sum(reference[idx] is not None and reference[idx]['reason']=='TP' for idx in split_ids-ids),
                        misses=summary([reference[idx]['gross']-cost*reference[idx]['cost'] for idx in split_ids-ids if reference[idx]]),
                        net_usd=daily.sum(),per_signal_usd=ratio(daily.sum(),len(split_ids)),
                        gross_tail=sum(item[4]<-1-1e-9 for item in events),skips=replay['skipped'],
                        gross_tail_frequency=ratio(sum(item[4]<-1-1e-9 for item in events),len(events)),
                        reasons=Counter(item[5] for item in events),paired_ci_usd=np.quantile(delta[sample].mean(axis=1),[.025,.975]),
                        paired_hac=research.newey_west_hac_tstat(delta)[0] if delta.std()>1e-10 else None)
                    if capped and (split=='OOS' or name in RULES):
                        stats['mc']=scenario(replay['tape'])
                        if name in RULES and split=='OOS':
                            without_best={part:np.delete(series,np.argmax(replay['tape']['close']),axis=0) for part,series in replay['tape'].items()}
                            stats['mc_without_best_day']=scenario(without_best)
                            stats['mc_recovery']=scenario(replay['tape'],start=equity)
                            stats['mc_sensitivity']={f'{field}={value}':scenario(replay['tape'],**{field:value})['200']['prob']
                                for field,values in [('block',(2.4,3.6)),('overall',(400,600)),('daily_budget',(120,180))] for value in values}
                    if name in RULES:
                        stats['events']=events
                    result[key]=stats
        results[name]=result
    return results,baseline,predictions[10.]


def check_simulator():
    signal=dict(sign=1,atr=4.,ref=100.,session='Asia',expansion=1,width=4,stamp=0)
    def run(path,**options):
        return simulate(dict(signal,path=np.array(path,float)),options)
    assert run([[100,140,89,105]])['gross']==-1
    assert run([[100,103,97,102],[86,89,85,88]])['gross']==-14/9
    assert run([[100,140,99,102]],retrace=.25,ttl=4) is None
    assert run([[100,140,97,102]],retrace=.25,ttl=4)['reason']=='boundary mark'
    assert run([[100,114,98,110],[110,111,97,101],[101,102,98,101]],trigger=1.,lock=0.)['reason']=='lock'
    assert run([[100,103,97,102],[102,103,97,101],[99,100,96,98]],wait=1,progress=.5)['gross']==-1/9
    assert run([[100,102,98,100],[100,101,98,100],[100,101,97,100]],retrace=.5,ttl=1) is None
    short=dict(signal,sign=-1,path=np.array([[100,110,60,90]],float))
    assert simulate(short,{})['gross']==-1
    print('Simulator checks passed: dual hits, gaps, retests, expiry, delayed BE and time exits.')


def diagnostics(signals,baseline,frames,forecasts):
    results=[]
    landmarks={}
    for idx,(signal,trade) in enumerate(zip(signals,baseline)):
        row={key:value for key,value in signal.items() if key not in ('path','opp')}
        row.update(idx=idx,forecast=forecasts[idx],split=next(key for key,(lo,hi) in SPLITS.items() if lo<=row['stamp']<hi))
        results.append(row)
        if not trade:
            continue
        row.update({key:value for key,value in trade.items() if key not in ('marks','landmarks')})
        for elapsed,current,peak in trade['landmarks']:
            group=f"{row['split']}/{elapsed}/{'stalled' if peak<.5 else 'progress'}/{'negative' if current<0 else 'nonnegative'}"
            landmarks.setdefault(group,[]).append(trade['gross']-current)
        if trade['reason'] not in ('SL','gap'):
            continue
        sign=row['sign']
        path=signal['path']
        stop_at=len(trade['marks'])-1
        penetration=sign*(row['shelf']-path[stop_at,2 if sign>0 else 1])/row['atr']
        row['sweep']=.2<=penetration<=.6
        row['penetration']=penetration
        after=path[stop_at+1:stop_at+33,1 if sign>0 else 2]
        row['resumed_8h']=bool(np.any(sign*(after-trade['entry'])>=trade['distance'])) if len(after)==32 else None
    by_symbol={}
    for symbol in sorted(set(row['sym'] for row in results)):
        trades=[row for row in results if row['sym']==symbol and row['split']=='OOS' and 'gross' in row]
        by_symbol[symbol]={factor:summary([row['gross']-mult*row['cost'] for row in trades])
                           for factor,mult in [('gross',0),('net1',1),('net2',2)]}
    return dict(events=results,landmarks={key:summary(vals) for key,vals in landmarks.items()},symbols=by_symbol)


def clean(value):
    if isinstance(value,dict):
        return {key:clean(item) for key,item in value.items()}
    if isinstance(value,(list,tuple,np.ndarray)):
        return [clean(item) for item in value]
    if isinstance(value,np.generic):
        value=value.item()
    if isinstance(value,float):
        return round(value,8) if math.isfinite(value) else None
    return value


def fmt(value, digits=2):
    return '—' if value is None else f'{value:.{digits}f}'


def pct(value):
    return '—' if value is None else f'{100*value:.1f}%'


def bounds(values):
    return ' to '.join(fmt(value) for value in values)


def render(output):
    raw,ledger,study=output['raw'],output['ledger'],output['studies']
    account,book=raw['account'],raw['book']
    rows=ledger['rows']
    live=[row for row in rows if row['mode']=='LIVE']
    dry=[row for row in rows if row['mode']=='DRY']
    losses=[row for row in dry if row['realized_r']<0]
    matched=[row for row in losses if 'body_atr' in row]
    paths=[row for row in matched if row['path']=='SL replay']
    current=[row for row in live if row['phase']=='current']
    summary_dry=ledger['groups']['DRY']['mode']['DRY']
    events=output['diagnostics']['events']
    baseline=study['bracket']['OOS_2x_book']
    lines=[]
    def say(text):
        lines.extend([text,''])
    def table(header,data):
        lines.append('| '+header+' |')
        lines.append('|'+ '---|'*(1+header.count('|')))
        for cells in data:
            lines.append('| '+' | '.join(str(cell) for cell in cells)+' |')
        lines.append('')
    say('# Z2 + BOS · Why stops were hit\n\n**17 December 2026 · Offline decision memo · No production changes**')
    say(f"**Decision: no new trading rule clears validation.** The paper book has {len(losses)} losses; {ledger['round_trips']['1']} visited +1R. That is not the number a stop change would save. The current account has {len(current)} closed engine trades, none recorded at +1.25R. No new stop at that threshold could have protected them on recorded MFE. Fix the accounting and executable-price record before changing exits or increasing risk.")
    say(f"**Evidence boundary.** Zero strict publication-time trades. {len(events)} chronological archive signals, {baseline['opportunities']} in the holdout and {baseline['n']} admitted by the test book. Maximum holdout DSR across {len(study)} settings at double cost: {max(item['OOS_2x_book']['dsr'] or 0 for item in study.values()):.3f}. The archive lacks first-seen liquidation timestamps, historical eligibility, and synchronized broker quotes. No claim of untouched production OOS, unbiased universe coverage, or expected account return follows. All liquidation amounts are estimates.")
    say('## 1 · Which ledger is right?')
    say(f"SQLite `engine/data/live_trades.db`, read-only transaction, `latest_snapshot` at **{raw['at']}**. Login {account['login']}. Balance ${account['balance']:,.2f}, equity ${account['equity']:,.2f}, floating ${account['floating_profit']:.2f}. ${5200-account['equity']:.2f} from $5,200 on equity; ${5200-account['balance']:.2f} on balance. Open: "+', '.join(f"{pos['symbol']} {pos['side']} {pos['volume']} #{pos['ticket']} ({'engine' if pos['is_engine'] else 'manual'}, ${pos['pnl']:.2f})" for pos in raw['positions'])+f". Pending {len(raw['pending'])}. This is a cached book, not a new MT5 query.")
    say(f"Balance minus $5,000 = **${account['balance']-5000:.2f}**. Executor history ${account['closed_pnl']:.2f}; store exit-only history ${book['closed_pnl_usd']:.2f} (gap ${abs(account['closed_pnl']-book['closed_pnl_usd']):.2f}). `z2_live_executor.py:783` includes opening commissions and fees; `live_trade_store.py:1304` selects only entry flag 1 and omits fees. Store equity ${book['equity_usd']:.2f} also differs from the same tick’s balance + floating: line 1332 reuses a previous snapshot. The supplied −$90.92 combines exit-only P&L with the old floating mark, not all-in account loss. Reconcile the raw deals before attributing every cent.")
    say(f"The stored account epoch is {iso(raw['epoch']['ts'])}. Current engine exits **${sum(row['realized_pnl_usd'] for row in current):.2f}**; prior exits ${sum(row['realized_pnl_usd'] for row in live if row not in current):.2f}. Other exit P&L by difference ${book['closed_pnl_usd']-sum(row['realized_pnl_usd'] for row in current):.2f}. Live IDs are not all stopouts: XMR was a win, and a generic `MT5_DEAL_CLOSE` is not a broker reason code.")
    table('ID / ticket | Group | Symbol | Open UTC | Raw close epoch | MFE / MAE R | Exit $ / R | Price R | Band',[
        (f"{row['id']} / {row['ticket']}",row['phase'],row['sym'],row['open_utc'][5:19],row['closed_ts'],
         f"{row['max_r']:.4f} / {row['mae_r']:.4f}",f"{row['realized_pnl_usd']:.2f} / {row['realized_r']:.3f}",fmt(row['stop_price_r'],3),row['archetype']) for row in live])
    say('Price R = signed exit move / original logical stop distance, distinct from broker P&L / booked USD risk. Raw close times are broker epochs, not proven UTC. The current duration estimate subtracts two hours, consistent with the alert sequence; prior durations unknown. IDs 5972, 5976 and 5982 have the same raw exit second. YFI #5982 lost far more than the price change implies although the recorded exit remained inside the stop. Reconcile ticket-level fills, conversion rate, fees and swaps; neither a weekend gap nor a stop at −5.769R is established. YFI #5970 has a separate logical-stop event (bid 1307.95, ask 1309.05, ledger exit 1310.05).')
    table('ID | Fill | Logical / initial broker stop | Exit | Adverse vs broker stop | Log lag s | Signed gap vs DRY bp | Excess loss $',[
        (row['id'],fmt(row['entry_price'],5),f"{row['orig_sl_price']} / {row['server']}",row['exit_price'],fmt(row['exit_minus_server_adverse'],5),row['signal_to_log_s'],fmt(row['signed_basis_bps']),fmt(row['excess_loss_usd'])) for row in live])
    say('Positive gap is an adverse entry relative to DRY. It mixes venue basis and latency; `opened_ts` is the cycle time, not a GUI acknowledgement. No closed fill has a paired spread record. Negative stop residual means better than the initial server stop, not measured slippage. The GUI alerts for AMD, NVDA and AUDUSD show logical touches, not automatic exits. Current snapshot `trade_expert=False`; broker protection and advisory state differ.')
    say('**Where the equity risk came from.** AMD and NVDA short exposure overlapped. At observed size, using the USD/share moves implied by their exits, AMD: 1.77 × (447.73 − 435.28) = $22.04 to the server stop versus $18.80 booked; $0.17/share beyond that stop adds $0.30. NVDA: 11.57 × (122.98 − 120.69) = $26.50 versus $24.99 booked; no overshoot is needed. AUDUSD reached 0.64232, not its 0.64215 logical stop. These are historical tickets, not proof the current launcher produced them. Lot-step metadata at those fills is missing.')
    say('## 2 · Paper losses and friction')
    say(f"{summary_dry['wins']}W / {summary_dry['losses']}L; WR {pct(summary_dry['wr'])}. Gross ${summary_dry['total']:,.2f}, PF {summary_dry['pf']:.3f}. Estimated cost ${summary_dry['cost']:.2f} ({pct(summary_dry['cost']/summary_dry['total'])} of gross net P&L). Closed after 1× ${summary_dry['net'][0]['total']:,.2f}, PF {summary_dry['net'][0]['pf']:.3f}; after 2× ${summary_dry['net'][1]['total']:,.2f}, PF {summary_dry['net'][1]['pf']:.3f}. Open paper mark ${ledger['open_dry']:.2f}; marked total less closed costs ${summary_dry['net'][0]['total']+ledger['open_dry']:,.2f}. No forward claim: {ledger['counts']['DRY_ARCHIVED']} archived and {ledger['counts']['DRY_CAPPED']} capped Z2 rows are outside this selected cohort. Ledger insertion order includes historical backfills.")
    say('`live_trade_store.py:1959` charges risk × 0.001 / max(stop fraction, 0.0001). This is assumed 10 bp round trip, not measured MT5 friction. FX alone carries $393.42. Narrow stops buy more notional per dollar at risk. The single paper gross tail is GBPNZD #6048; count net tails separately because cost pushes any ordinary −1R beyond −1R.')
    groups=ledger['groups']['DRY']
    table('Dry loss type | n | Gross $ | Cost $ | Median Z | Median MFE | Median MAE | Gross below −1R',[
        (key,item['n'],fmt(item['total']),fmt(item['cost']),*[fmt(item['loss_medians'][field]) for field in ('z_score','max_r','mae_r')],item['tails'])
        for key,item in groups['archetype'].items() if key!='win'])
    say('Immediate = stop in ≤60 min with MFE <0.25R. Remaining sub-0.25R cases stay separate. “Noise” describes MFE, not causation. Nested loss counts: **54 at ≥1R, 44 at ≥1.25R, 16 at ≥2R**. SUDO_TP is a label, not a realized partial. MAE can include the full stop candle. GUI MFE can use the wrong side (`z2_live_executor.py:1490` uses bid for shorts and ask for longs); do not equate MFE with executable profit.')
    table('DRY segment | n | Losses | ≥1R reversals | Gross $ | Cost $ | Net 2× $ | PF 2×',[
        (key,item['n'],item['losses'],item['round_trips'],fmt(item['total']),fmt(item['cost']),fmt(item['net'][1]['total']),fmt(item['net'][1]['pf']))
        for group in ('asset','session','vol','ou_state') for key,item in groups[group].items()])
    say(f"**Bar evidence:** latest warehouse close {max(item['last_close'] for item in output['inventory'].values())}. No live path covered. Matched {len(matched)}/{len(losses)} paper losses by symbol, exact BOS time and close within 1 ppm; {sum(row['range_atr']>1.5 for row in matched)} exceeded 1.5 ATR range and {sum(row['body_atr']>1.5 for row in matched)} exceeded 1.5 ATR body. {len(paths)} complete stop paths; {sum(bool(row.get('resumed_8h')) for row in paths)} returned to +1R from original entry within the next 16 bars. A 0.4 ATR shelf was wider than the close stop in {sum(row.get('shelf_atr',0)+.4>2.25 for row in matched)}/{len(matched)} matched cases. No diagnosis for missing paths. OU is a descriptive AR(1) of 96 log closes: −ln2/lnφ for 0<φ<1, fast ≤12 bars. Expanding = trailing 288-bar ATR% rank ≥0.5.")
    table('ID | Body / range ATR | Wick / shelf ATR | Signed EMA ATR | OU bars | Stop-bar penetration ATR | +1R within 8h',[
        (row['id'],f"{fmt(row['body_atr'])} / {fmt(row['range_atr'])}",f"{fmt(row.get('wick_atr'))} / {fmt(row.get('shelf_atr'))}",fmt(row['dev']),fmt(row['ou']),fmt(row.get('penetration_atr')),row.get('resumed_8h','—')) for row in matched])
    say('## 3 · Fixed calendar replay')
    say('Event-time only. Read all local M30 warehouse partitions. Use paired `real_*_liq_usd` CoinGlass estimates only (BTC, ETH, SOL, XRP, XAU), never fitted synthetic estimates or the current toggle set. Require closed, complete bars. No publication field was found. Do not backdate the December parity snapshot. Only BTC and ETH overlap today’s enabled set. The tape is not representative of stock CFDs, spot FX, earnings or gap risk.')
    say('`scan_candles_z2_state` with Markov bidirectional, SQZ off, MIXED as a neutral universe assumption. Positive-median log1p Z over trailing 288 slots; short >2, long >3. Completed H4 EMA233, prior day state, breakout within 12 bars, ≤50 ATR extension. The scanner already vetoes excessive signed 1h movement. Prefix scores and signals checked at both cuts. Use prior price history for ATR/EMA warmup. No use of the scanner’s forward outcomes. IS Oct 19–Nov 8, validation Nov 9–18, holdout Nov 19–29, 2026 UTC. Separate flat-start books, boundary positions marked not counted as cash. No historical macro, publication or training vintage inferred. These dates have been examined before; not a virgin test.')
    say('Baseline buys/sells next M15 open after M30 BOS, not the BOS close. Drift veto 0.75R. SL 2.25 ATR from fill; TP 3.5R. Next-bar changes only. Gap exits at worse open, SL first on ambiguous bars. Test-book proxy: $20 risk, $50 total, ≤3 positions, one per represented class, one per symbol, current-day risk check, same-stamp priority Z then symbol. No FX conversion, actual margin, live order routing or quote-based spread gates simulated. Limits tie up capacity until expiry or exit. Fixed 10/20 bp total friction; not incremental on top of live costs.')
    say('**Holdout matrix · constrained book.** IS/Val/OOS are net R per fill at 1×, then holdout 2×. Remaining metrics at 2×. WR and PF on net R incl. boundary marks. Sharpe/Sortino are unannualized daily USD ratios; DD uses adverse intrabar marks. CI is daily USD mean from 4,000 circular stationary resamples (mean 3 days). HAC uses Bartlett weights, floor(n⅓) lags. DSR uses the repository skew/kurtosis adjustment and null SR dispersion 1/√(days−1). Full results for both stresses, closed-only stats, gross and net tails and paired deltas in JSON.')
    def matrix(name):
        series=study[name]
        stats=series['OOS_2x_book']
        return (name,stats['n'],*[fmt(series[key+'_book'].get('mean'),3) for key in ('IS_1x','VAL_1x','OOS_1x','OOS_2x')],
                pct(stats.get('wr')),fmt(stats.get('pf')),fmt(stats['sharpe']),fmt(stats['sortino']),fmt(stats['dsr'],3),fmt(stats['hac']),
                fmt(stats['max_dd_usd']),fmt(stats['net_usd']),bounds(stats['day_ci_usd']),pct(stats['gross_tail_frequency']),pct(stats['net_tail']))
    table('Policy | n | IS | Val | OOS | OOS 2× | WR | PF | SR | So | DSR | HAC t | DD $ | Net $ | 95% $/day | Gross tail | Net tail',[matrix(name) for name in RULES])
    describe_study(output,say,table)
    BASE.with_suffix('.md').write_text('\n'.join(lines),encoding='utf8')
    pd.DataFrame(rows).to_csv(BASE.with_suffix('.csv'),index=False)


def describe_study(output,say,table):
    ledger,study,diag=output['ledger'],output['studies'],output['diagnostics']
    say('**Entry selection.** Retests are limit prices at BOS close minus direction × range × retrace fraction, good for four M30 bars or sixteen for 8h. Require strict trade-through, no price improvement, no fill-bar TP or MFE credit. These are fill proxies, not queue simulations. The following table removes book competition. Missed TP counts exclude unresolved marks.')
    table('OOS isolated | Filled / offered | Missed TP | Missed positive marks incl. TP | Missed baseline net R | Net $ per signal 2×',[
        (name,f"{stats['n']} / {stats['opportunities']}",stats['foregone_tp'],stats['misses'].get('wins',0),fmt(stats['misses'].get('total',0)),fmt(stats['per_signal_usd']))
        for name in ('bracket','retest25','retest382','retest50','retest8h','micro') for stats in [study[name]['OOS_2x_single']]])
    say('`micro` waits for the first post-BOS M15 close beyond the BOS extreme and takes the next open. `early15` is a different population: use a fresh production watch at spike close, require the first M15 break through the spike and aligned EMA/Markov/crowding, enter next open with spike ATR. It does not condition on eventual M30 success or pretend a completed Z was known inside the spike. No test of unrecorded intrabar liquidation updates. `shelf` replaces distance by the adverse BOS/spike extreme plus 0.4 ATR. `anti_chase` vetoes BOS range >1.5 ATR.')
    stopped=[row for row in diag['events'] if row['reason'] in ('SL','gap')]
    swept=[row for row in stopped if row['sweep'] and row['resumed_8h'] is not None]
    say(f"Across all splits, {len(swept)}/{len(stopped)} baseline stop paths had a 0.2–0.6 ATR penetration of the wider wick and complete eight-hour follow-up; {sum(row['resumed_8h'] for row in swept)} returned to +1R. This is a post-exit label, never a feature. The warehouse evidence does not establish widespread stop hunting.")
    prior=output['prior']
    say(f"**Why the older result differs.** The earlier archive reported {prior['OOS']['cost_1x']['exp_r']:.4f}R on {prior['OOS']['cost_1x']['n']} asset-relative OOS outcomes; {prior['exit_reasons']['OPEN_MTM']} full-panel observations were open marks. `z2_multiclass_research.py:516` does not pin the Markov/SQZ settings. `z2_exit_policy_research.py:227` splits by entry without purging overlapping labels; line 229 prices different costs. Line 345 checks pullbacks beyond an already completed TP. Its 44% statistic is not a valid pre-TP giveback probability. This corrects the earlier recommendation: the old result did not justify enabling hold-bracket. A loss-conditioned MFE rate does not count winners forfeited, fees, or replacement trades.")
    def transfer(split,name):
        first=study['bracket'][split+'_2x_single']['events']
        second={event[0]:event for event in study[name][split+'_2x_single']['events']}
        saved=[event for event in first if event[5]=='SL' and second[event[0]][2]>event[2]+.001]
        cut=[event for event in first if event[5]=='TP' and second[event[0]][2]<event[2]-.001]
        return (split,name,len(saved),len(cut),fmt(sum(second[event[0]][2]-event[2] for event in first)))
    table('Split | Policy | SL improved | TP reduced | Paired change $ 2× incl. marks',[
        transfer(split,name) for split in SPLITS for name in ('be1','be125','partial','stagnation')])
    say('`be1` locks gross 0 at 1R, `be125` locks gross 0.05R at 1.25R. Neither guarantees net breakeven. `partial` sells half at the next open only after 1.25R and opposite eligible Z>2. `stagnation` exits next open after 8 M30 bars if MFE <0.5R. Below: conditional remaining gross R (exit minus current mark) for still-open, stalled entries. Negative means holding hurt. The sign changed across splits; see JSON for 6/8/10/12 bars.')
    table('Split / elapsed / state / current R | n | E[remaining R]',[(key,value['n'],fmt(value['mean'],3)) for key,value in sorted(diag['landmarks'].items()) if '/8/stalled/' in key])
    say('**Meta model.** Expanding ridge-logit, L2=10, unpenalized intercept. Refit on ≥15 prior resolved outcomes, both classes, strictly before each decision; normalize on training history, impute missing standardized values to zero. Cold start uses baseline. Target = TP before stop. This is prequential testing, not a fixed model trained on future labels. Inputs: spike Z, log long/short ratio, prior same-side cluster, BOS range/body/ATR, CLV, rejection wick, EMA slope and standardized extension, simple 30m/1h RSI, trailing Garman–Klass and ATR ranks, taker delta, prior-bar BTC/ETH flow, funding, OI and price/OI signs. No timestamped Coinbase, L2, ETF, earnings or value-area series joined. No optimization of missing variables.')
    say('`meta` admits p≥0.25. `kelly` uses half of (p×gain−(1−p)×loss)/(gain×loss) on a fixed $5,000 base with 1× cost-adjusted payoff; scalar clipped to 0.5–1.5, then $20 hard cap. This is a research throttle, potentially below the launcher floor. `unbucketed` keeps book limits; `corr` substitutes signed aligned 240-bar log-return correlation ≥0.70, ≥60 observations, same-class fallback on missing data. `overlay` adds this veto to static limits. No aligned AMD/NVDA series for a measured beta. Avoid-open and avoid-close are calendar proxies, not earnings blackouts.')
    say('## 4 · Account survival scenarios')
    say('**Not pass forecasts.** 10,000 stationary resamples of the 11 holdout UTC days, 60-day horizon, geometric mean block 3 days. Start $5,000. Resample each day’s closed net cash, ordered exit flags and adverse intraday equity relative to opening balance together. Count end-of-day realized balance ≥$5,200 / ≥$5,500 before a breach; check daily $150 and total **assumed $500** loss floor first. No contract-specific overall rule verified; $400/$600 scenarios in JSON. These are analytical boundaries, not verified firm terms. Carry and pending state are not rebuilt across resampled block seams. Medians count successful paths only. VaR and worst-1% mean use signed 60-day losses, continuing after targets and stopping at breach. Streak uses gross SL/gap exits; same-day ordering is approximate on breach. No new extreme can be generated outside observed day shocks. With so few days, near-certain simulated passes and zero breaches are especially unreliable.')
    def survival(name,mult):
        stats=study[name][f'OOS_{mult}x_book']
        model=stats['mc']
        def hit(target):
            data=model[target]
            return f"{100*data['prob']:.2f}% / {fmt(data['days'],1)} / {fmt(data['closes'],1)}"
        return (name,mult,hit('200'),hit('500'),pct(model['breach60']),pct(model['streak5']),model['max_streak'],
                fmt(model['var95']),fmt(model['cvar99']),pct(stats['mc_without_best_day']['200']['prob']))
    table('Policy | Cost | +200 p / days / closes | +500 p / days / closes | Breach | ≥5 SL | Worst run | VaR95 $ | CVaR99 $ | +200 omit best day',[
        survival(name,mult) for name in RULES for mult in (1,2)])
    say('`mc_recovery` in JSON starts at the frozen equity with the same absolute targets and assumes no inherited positions. It is a stress scenario, not the actual open book. The simulation does not model minimum trading days, session rules, rejected orders, earnings gaps, spread tails, swaps or profit distributions outside this sample.')
    say('## 5 · Ranked engineering decisions')
    say('Ranked by control priority, not by maximizing holdout profit. The first three are correctness work: no defensible WR, PF or equity lift can be assigned without historical fills. The last two are rejected shadow experiments. No code or account setting has been changed by this audit.')
    say('1. **Reconcile one account snapshot.** `engine/live_trade_store.py:985` → `update_open_marks`: group deals by login, stable position ID and unique deal ticket; include IN, OUT, INOUT and OUT_BY profit + commission + fee + swap once. Separate cash operations. Publish balance, equity, marks and broker-clock correction from one probe. Reject if cash or equity reconciliation exceeds one account cent or if a ticket lacks an unambiguous owner. Reconstruct YFI before treating it as a gap.')
    say('2. **Size the actual protection.** `engine/z2_live_executor.py:1818` → `_execute_fresh_signals`, `scripts/mt5_order_risk.py:38` → `size_order`: solve the broker lot grid with `−order_calc_profit(side, symbol, lots, adverse_fill, server_SL) + fees ≤ min($20, factor room, book room, daily room, overall room)`. For a short use executable ask at exit; do not add spread twice. Recheck after fill. Reject uncertain or over-budget sizes, gaps outside stress and unresolved orders. Compare submitted and confirmed ticket, volume, stop and price; do not increase minimum-lot exceptions.')
    say('3. **Capture events, not hindsight.** `engine/liq_z2_tracker.py:939` → `scan_candles_z2_state`, `engine/mt5_gui_executor.py:351` → `place_market_order_via_gui`, `engine/z2_live_executor.py:1442` → `_track_gui_position_states`: record first-seen source/version, gate snapshot, rejected candidates, signal, submit and acknowledgement clocks, bid/ask and depth. For shorts measure MFE on ask lows, longs bid highs, only after fill. Reject stale or untimeable observations. A GUI advisory is not a venue amendment.')
    say('4. **Retain the static cap as the control.** `engine/z2_live_executor.py:1591` → `_signed_return_corr`: shadow `overlay`, never replace the static family rule on this evidence. Record rejected same-factor opportunities, all manual and pending risk. Reject if missing joint history weakens the static cap or if the stressed paired lower bound is nonpositive.')
    say('5. **Shadow stagnation, not an automatic BE.** `engine/z2_live_executor.py:1202` → `_manage_trailing_stops`: test the next-open time rule specified above without routing orders. Reject on weaker validation, increased DD, failed sensitivity or if the executable route cannot implement it. Do not substitute a simulated partial for an actual GUI exit.')
    def change(name):
        stats=study[name]['OOS_2x_book']
        base=study['bracket']['OOS_2x_book']
        perturb=[record['OOS_2x_book']['net_usd'] for key,record in study.items() if key.startswith(name+':')]
        return (name,fmt(100*(stats['wr']-base['wr'])),fmt(stats['pf']-base['pf']) if stats['pf'] is not None else '—',
                fmt(stats['net_usd']-base['net_usd']),fmt(study[name]['VAL_2x_book']['net_usd']-study['bracket']['VAL_2x_book']['net_usd']),
                bounds(stats['paired_ci_usd']),bounds([min(perturb),max(perturb)]) if perturb else '—')
    table('Observed vs bracket 2× | ΔWR pp | ΔPF | ΔOOS $ | ΔVal $ | Paired 95% $/day | ±20% OOS $ range',[
        change(name) for name in RULES if name!='bracket'])
    say('One-at-a-time ±20% perturbations of nonzero numeric policy knobs, rounding discrete bars. Fixed identity thresholds, market clocks, book limits and data windows are design constants, not fitted knobs. Block size and loss-limit sensitivity are reported separately. The full trial count includes perturbations. No parameter search or OOS-selected winner. These are sample differences, not expected dollar gains.')
    say('**Release gate:** no deployment before a new forward-only sample with complete point-in-time evidence, logged borrow/spread/slippage, unambiguous broker identity and verified account rules. Lock one candidate before testing. Require positive 2× paired lower 95% bounds in validation and holdout, DSR ≥0.95, no worsening of stressed DD or tail rate, and positive stressed deltas across all perturbations. Require no unresolved reconciliation errors. Until then, no risk increase or target-driven sizing. Post-funding: start in shadow, then an operator-approved reduced-size pilot only after those gates; roll back on any failure and require a fresh holdout before scaling.')
    say('## Appendix · Heterogeneity and data coverage')
    say('One-sided exact binomial tests against gross bracket break-even 1/4.5 with Benjamini–Hochberg across all closed paper symbols. Beta-binomial prior fitted by marginal likelihood within classes containing ≥5 symbols, pooled otherwise. Posterior EV assumes fixed −1/+3.5 payoffs less mean double cost, not gap-proof. Priors are retrospective only. Per-symbol DSR uses close-ordered net R at 2× where estimable, not the daily portfolio series. No name clears a 5% false-discovery cutoff. Even a perfect historical record is not promotion evidence.')
    table('DRY | W/n | Gross $ | Cost $ | Net 2× $ | Shrunk WR | 95% WR | Shrunk 2× R | q | DSR',[
        (symbol,f"{item['wins']}/{item['n']}",fmt(group['total']),fmt(group['cost']),fmt(group['net'][1]['total']),pct(item['posterior_wr']),
         ' to '.join(map(pct,item['ci'])),fmt(item['posterior_ev_2x']),fmt(item['q']),fmt(item['dsr_2x']))
        for symbol,item in ledger['eb'].items() for group in [ledger['groups']['DRY']['sym'][symbol]]])
    table('Archive only / unstacked | OOS n | Gross EV | 1× EV | 2× EV',[
        (symbol,item['gross']['n'],*[fmt(item[key].get('mean'),4) for key in ('gross','net1','net2')]) for symbol,item in diag['symbols'].items()])
    say('SOL flips negative at double modeled cost, not proven empirical broker spread. No defensible empirical negative-EV list exists without fill-time spreads and matched overnight paths. BABA, EURGBP, GBPSGD and GBPUSD went from positive paper gross to negative after double cost in the selected ledger, not in a blind holdout. The December parity snapshot is a cross-section only; a minimum lot near the risk band can leave no second affordable increment. Do not apply current specs to older trades.')
    table('Parity symbol | MT5 | Tick | Lot step | Min lot $ | Spread/stop',[
        (item['sym'],item.get('msym'),item.get('tick_size'),item.get('vol_step'),item.get('min_lot_risk_usd'),pct(item.get('spread_sl_ratio'))) for item in output['parity']['symbols']])
    say('**Reproduction.** From repo root: `python -B liquidation_terminal/scripts/z2_stop_audit.py` uses the adjacent frozen SQLite extract; `--render` only regenerates tables and CSV. `--refresh` deliberately replaces the frozen cohort with a new read-only sample; treat the dated narrative as specific to this run. The JSON records SHA-256 inputs, split epochs, raw logs, ordered opportunities, event IDs, per-configuration stats, cash scenarios and sensitivities. CSV gives one row per closed ticket; empty fields mean unavailable, not zero. NY labels use New York civil time weekdays 09:30–11:00 / 11:00–15:00 / 15:00–16:00; otherwise Asia 00–07 UTC, London 07–14:30, other hours residual. No exchange holiday calendar used.')


def main():
    check_simulator()
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--refresh',action='store_true',help='Replace the frozen ledger sample from read-only SQLite')
    parser.add_argument('--render',action='store_true',help='Render existing JSON without resampling')
    args=parser.parse_args()
    if args.render:
        output=json.loads(BASE.with_suffix('.json').read_text(encoding='utf8'))
    else:
        frozen=BASE.with_suffix('.snapshot.json')
        if not frozen.exists() or args.refresh:
            frozen.write_text(json.dumps(snapshot(),ensure_ascii=True,allow_nan=False),encoding='utf8')
        raw=json.loads(frozen.read_text(encoding='utf8'))
        frames,micro,signals,inventory,early=load_data()
        prepare(signals,frames,micro)
        ledger=forensics(raw,frames)
        results,baseline,forecasts=run_study(signals,frames,raw['account']['equity'],early)
        files=[frozen,Path(__file__),Path(tracker.__file__),Path(research.__file__),Path(score_z2_batch.__code__.co_filename),
               Path(_enrich_orderflow_features.__code__.co_filename),*sorted(WAREHOUSE.glob('*_m30.parquet')),
               *sorted(WAREHOUSE.glob('*_h4.parquet')),*[WAREHOUSE/f'{sym}_m15.parquet' for sym in micro]]
        hashes={str(path.relative_to(ROOT)):hashlib.sha256(path.read_bytes()).hexdigest() for path in files}
        narrative=json.loads((ROOT/'data/macro_narrative.json').read_text(encoding='utf8'))
        prior=json.loads((REPORT/'z2_exit_policy_research_2026-12-17.json').read_text(encoding='utf8'))
        parity=json.loads((REPORT/'mt5_symbol_parity_audit_2026-12-17.json').read_text(encoding='utf8'))
        output=clean(dict(raw={key:value for key,value in raw.items() if key!='trades'},ledger=ledger,
            active=[sym for sym,entry in narrative['assets'].items() if entry['enabled']],
            prior=prior['policies']['BRACKET_3.5R'],parity=parity,hashes=hashes,inventory=inventory,
            splits=SPLITS,seed=SEED,paths=PATHS,strict_pit_trades=0,decision='NO PROMOTION',
            evidence='Conditional event-time archive replay only. Source publication and historic universe unverified.',
            studies=results,early=[{key:val for key,val in row.items() if key!='path'} for row in early],
            diagnostics=diagnostics(signals,baseline,frames,forecasts)))
        BASE.with_suffix('.json').write_text(json.dumps(output,indent=1,allow_nan=False),encoding='utf8')
    print(output['raw']['at'],output['ledger']['counts'],len(output['diagnostics']['events']),len(output['early']))
    render(output)


if __name__=='__main__':
    main()
