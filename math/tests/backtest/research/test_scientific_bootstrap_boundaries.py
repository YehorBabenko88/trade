import math
import pytest
from math_backtest.market_store import Candle,MemoryMarketStore
from math_backtest.research.scientific_bootstrap import build_symbol_science
from math_backtest.research.scalp_bootstrap import historical_scalp_events


@pytest.mark.parametrize('n',[30,40,41])
def test_joint_science_warmup_covers_every_downstream_method(n):
    store=MemoryMarketStore().add_candles([Candle('BTC','1m',i*60000,100,101,99,100+i*.01,1) for i in range(n)])
    result=build_symbol_science(store,'BTC')
    assert result['status']==('READY' if n>=41 else 'INSUFFICIENT')


def bars():
    rows=[]
    for i in range(60):
        price=100+.12*math.sin(i*.7)
        rows.append({'t':i*60000,'open':price,'high':price+.03,'low':price-.03,
                     'close':price,'volume':100,'turnover':10000})
    return rows


def test_scalp_features_and_state_are_invariant_to_future_prices():
    before=bars();after=bars();after[31]={**after[31],'close':102,'high':103}
    def causal(rows):
        return [{k:v for k,v in e.items() if k!='outcome'} for e in historical_scalp_events(rows,symbol='BTC')
                if e['event_ts_ms']<=30*60000]
    assert causal(before)
    assert causal(before)==causal(after)


def test_scalp_outcomes_record_their_own_later_availability():
    events=historical_scalp_events(bars(),symbol='BTC')
    labelled=[e for e in events if e['outcome']['next_1m_return_bps'] is not None]
    assert labelled
    assert all(e['outcome'].get('known_at_ms',0)>e['known_at_ms'] for e in labelled)
