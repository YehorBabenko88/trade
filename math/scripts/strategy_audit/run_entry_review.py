"""Frozen BTCUSDT entry hypotheses. Run read-only on a local audit snapshot.

python -m strategy_audit.run_entry_review <snapshot directory> <output JSON>
"""
from __future__ import annotations

from datetime import datetime, timezone
import csv
import json
from pathlib import Path
import sys

import numpy as np

from . import data, engine, evaluate

FRAME = 15
STEP = FRAME*data.MIN
HOLD = 1440
NOTIONAL = 100


def previous(values, n):
    return np.r_[np.full(n,np.nan),values[:-n]] if len(values)>n else np.full(len(values),np.nan)


def lookup(b, key, times):
    index = np.searchsorted(b['t'], times)
    bounded = np.minimum(index,len(b['t'])-1)
    return np.where((index<len(b['t'])) & (b['t'][bounded]==times), b[key][bounded], np.nan)


def signal_rows(m):
    b = data.resample(m,FRAME)
    day = data.resample(m,1440)
    t = b['t']
    dates = t//data.DAY*data.DAY
    prior_h,prior_l = (lookup(day,k,dates-data.DAY) for k in ('h','l'))
    outer_h,outer_l = (lookup(day,k,dates-2*data.DAY) for k in ('h','l'))
    prev_close = previous(b['c'],1)
    volume = np.r_[0,np.cumsum(b['v'])]
    mean = np.r_[np.full(20,np.nan),(volume[20:-1]-volume[:-21])/20]
    tape = b['buy']+b['sell']
    delta = np.divide(b['buy']-b['sell'],tape,out=np.full_like(tape,np.nan),where=tape>0)
    inside = (prior_h<outer_h) & (prior_l>outer_l)
    with np.errstate(invalid='ignore'):
        long = inside & (prev_close<=prior_h) & (b['c']>prior_h) & (b['v']>=1.5*mean)
        short = inside & (prev_close>=prior_l) & (b['c']<prior_l) & (b['v']>=1.5*mean)
    break_side = np.where(long,1,np.where(short,-1,0))
    break_level = np.where(long,prior_h,prior_l)

    session_h,session_l = (np.vstack([lookup(b,k,dates+i*STEP) for i in range(6)]) for k in ('h','l'))
    cap,base = session_h.max(axis=0),session_l.min(axis=0)
    time_since = t-dates
    active = (time_since>=6*STEP) & (time_since<10*60*data.MIN)
    span = b['h']-b['l']
    upper_close = b['c']>=b['l']+.6*span
    lower_close = b['c']<=b['l']+.4*span
    long = active & (b['l']<base*.9995) & (b['c']>base) & upper_close
    short = active & (b['h']>cap*1.0005) & (b['c']<cap) & lower_close
    reclaim = np.where(long & ~short,1,np.where(short & ~long,-1,0))
    range_level = np.where(reclaim>0,base,cap)
    for name,side,level,delta_gate in (
        ('inside_day_break',break_side,break_level,break_side*delta>=.08),
        ('utc_opening_range_reclaim',reclaim,range_level,reclaim*delta<=-.08),
    ):
        for require_delta in (False,True):
            chosen = np.flatnonzero((side!=0)&(delta_gate if require_delta else True))
            if name=='utc_opening_range_reclaim':
                _,first = np.unique(dates[chosen]+(side[chosen]>0),return_index=True)
                chosen = chosen[np.sort(first)]
            yield name+('_delta' if require_delta else ''),b,chosen,side[chosen],level[chosen],delta[chosen]


def execute(m, b, chosen, sides, levels):
    decision = b['t'][chosen]+STEP
    index = b['i1'][chosen]
    present = index<len(m['t'])
    present &= m['t'][np.minimum(index,len(m['t'])-1)]==decision
    chosen,index,sides,levels = (x[present] for x in (chosen,index,sides,levels))
    lower = np.minimum(levels,b['l'][chosen])*.9995
    upper = np.maximum(levels,b['h'][chosen])*1.0005
    stop = np.where(sides>0,lower,upper)
    quote = m['o'][index]; risk = sides*(quote-stop)/quote
    stop = np.where((risk>0)&(risk<=.025),stop,np.nan)
    target = quote*(1+sides*np.maximum(0,1.3*risk))
    result=engine.simulate(m,index,sides,stop,target,HOLD,history=engine.history(FRAME))
    actual = chosen[result.signal]
    assert np.array_equal(m['t'][result.entry],b['t'][actual]+STEP)
    assert not np.any(result.entry[1:]<=result.exit[:-1])
    assert np.all(result.net[result.reason==engine.TP]>=.01-1e-10)
    return result,actual,levels[result.signal]


def stats(m, trades):
    result = evaluate.describe(m,trades)
    result['net_usdt'] = float(trades.net.sum()*NOTIONAL)
    cumulative = np.r_[0,np.cumsum(trades.net*NOTIONAL)]
    result['max_drawdown_usdt'] = float(np.max(np.maximum.accumulate(cumulative)-cumulative))
    result['missing_funding_trade_count'] = 0
    for start,end in zip(trades.entry,trades.exit):
        a=(m['t'][start]//data.FUNDING_MS+1)*data.FUNDING_MS
        f=np.arange(a,m['t'][end]+1,data.FUNDING_MS,dtype='i8')
        idx=np.searchsorted(m['t'],f)
        if np.any(~np.isfinite(m['funding'][idx])):result['missing_funding_trade_count']+=1
    return result


def main(directory, path):
    m=data.load(directory)
    cutoff=int(datetime.now(timezone.utc).timestamp()*1000)//data.MIN*data.MIN-2*data.MIN
    m={k:v[m['t']<cutoff] for k,v in m.items()}
    split=evaluate.ms(evaluate.HOLDOUT)
    samples=[]
    out=dict(first_ms=int(m['t'][0]),last_ms=int(m['t'][-1]),minutes=len(m['t']),results=[])
    for name,b,chosen,side,level,_ in signal_rows(m):
        trades,bars,levels=execute(m,b,chosen,side,level)
        last=m['t'][trades.exit]; first=m['t'][trades.entry]
        rec=dict(name=name,signals=len(chosen),total=stats(m,trades),
                 through_2025=stats(m,trades.take(last<split)),since_2026=stats(m,trades.take(first>=split)),
                 control_2026=evaluate.control(m,trades.take(first>=split),runs=40))
        for i,j,base,p,s,net in zip(trades.entry,trades.exit,bars,levels,trades.side,trades.net):
            samples.append([name,int(b['t'][base]),int(m['t'][i]),int(m['t'][j]),int(s),float(p),float(m['o'][i]),float(net*NOTIONAL)])
        print(name,len(trades),round(rec['total']['net_usdt'],2),flush=True)
        out['results'].append(rec)
    path=Path(path)
    path.write_text(json.dumps(out,ensure_ascii=False,indent=2,allow_nan=False),encoding='utf-8')
    with path.with_name('entry-review-trades.csv').open('w',encoding='utf-8-sig',newline='') as f:
        w=csv.writer(f);w.writerow(['strategy','signal_bar_open_ms','signal_known_and_entry_ms','exit_minute_open_ms','side','reference_level','entry_open_before_slippage','net_usdt']);w.writerows(samples)


if __name__=='__main__':
    main(*sys.argv[1:])
