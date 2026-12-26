"""Entry timestamps and filters of the frozen local research setups."""
import sys
from pathlib import Path

import pytest

np=pytest.importorskip('numpy')
sys.path.insert(0,str(Path(__file__).resolve().parents[3]/'scripts'))
from strategy_audit import data, run_entry_review as review


def history():
    n=3*1440
    t=np.arange(n,dtype='i8')*data.MIN
    m=dict(t=t,o=np.full(n,100.),h=np.full(n,101.),l=np.full(n,99.),c=np.full(n,100.),
           v=np.ones(n),buy=np.full(n,.4),sell=np.full(n,.6),n=np.ones(n),funding=np.full(n,np.nan))
    m['h'][:1440]=104.; m['l'][:1440]=96.
    start=2*1440+90
    m['l'][start:start+15]=98.; m['h'][start:start+15]=101.
    m['c'][start+14]=100.5
    return m,start


def test_opening_range_only_trades_after_range_exists_and_fills_next_minute():
    m,start=history()
    name,b,signals,side,levels,_=next(x for x in review.signal_rows(m) if x[0]=='utc_opening_range_reclaim_delta')
    assert len(signals)==1 and b['t'][signals[0]]==start*data.MIN
    assert side.tolist()==[1] and levels.tolist()==[99.]
    result,_,_=review.execute(m,b,signals,side,levels)
    assert result.entry.tolist()==[start+15]
    missing={k:np.delete(v,start+15) for k,v in m.items()}
    _,b,signals,side,levels,_=next(x for x in review.signal_rows(missing) if x[0]==name)
    result,_,_=review.execute(missing,b,signals,side,levels)
    assert len(result)==0
