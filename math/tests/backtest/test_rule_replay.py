import json
from math_backtest import rule_replay as rr


def bar(ts, o, h, l, c, delta=1):
    return ts, [o,h,l,c,1,delta,1,None,None,None]


def test_entry_uses_next_open_and_stop_wins_if_both_hit():
    base, fields = rr.normalize(json.dumps({'kind':'strategy','side':'long','take_profit_pct':1.3,'stop_loss_pct':3,
                                            'when':['close','>',105]}))
    trades = []
    result = rr.run([bar(0,100,110,99,106),bar(60000,108,115,100,103)],base,fields,trades.append)
    t, = trades
    assert t['decision_ms'] == t['entry_ms'] == 60000 and t['entry_price'] == 108*(1+rr.SLIPPAGE)
    assert t['exit_reason'] == 'SL' and t['net_pct'] < -3 and result['trades'] == 1


def test_missing_minute_cancels_pending_order_and_small_tp_is_rejected():
    rule, fields = rr.normalize(json.dumps({'kind':'strategy','side':'long','take_profit_pct':.9,
                                             'when':['close','>',105]}))
    result = rr.run([bar(0,100,110,99,106),bar(120000,108,115,100,106),bar(180000,108,112,107,103)],
                    rule,fields,lambda _: None)
    assert result['trades'] == 0 and result['missing_minutes'] == 1
    assert result['skipped'] == {'TP_BELOW_MIN_NET':1}


def test_does_not_open_when_market_already_past_stop():
    rule, fields = rr.normalize(json.dumps({'kind':'strategy','side':'long','stop_loss_pct':.001,
                                             'when':['close','>',105]}))
    trades=[]
    result=rr.run([bar(0,100,110,99,106),bar(60000,108,115,100,103)],rule,fields,trades.append)
    assert trades==[] and result['skipped']=={'OPEN_BEYOND_STOP':1}


def test_week_and_delta_only_appear_after_period_has_closed():
    c = rr.Context()
    start = rr.MONDAY
    for i in range(rr.WEEK // rr.MINUTE):
        t = start+i*rr.MINUTE
        level, ctx = c.update(*bar(t,100,101,99,100,1 if i < 5 else 2),t-rr.MINUTE)
        assert level is None
        if i in (3,4,8,9):
            assert ctx['delta_5m_prev'] == (5 if i==9 else None)
    t = start+rr.WEEK
    level, _ = c.update(*bar(t,100,1000,1,101),t-rr.MINUTE)
    assert level == 101
    _, ctx = c.update(*bar(t+2*rr.MINUTE,100,101,99,100),t)
    assert ctx['delta_5m'] is None and ctx['delta_5m_prev'] is None


def test_russian_template_and_series_ignores_returns_across_gaps():
    rule, fields = rr.normalize('Подход к недельному уровню 1%\nТейк-профит 1,3%\nСтоп-лосс 3%\nДельта 5м растёт\nОдна позиция')
    assert rule['take_profit_pct'] == 1.3 and 'delta_5m_prev' in fields
    rule, fields = rr.normalize('{"kind":"series","field":"close","operation":"change"}')
    result = rr.run([bar(0,11,11,11,11),bar(rr.MINUTE,12,12,12,12),bar(3*rr.MINUTE,200,200,200,200)],
                    rule,fields,lambda _: None)
    assert result['series']['samples'] == 1 and result['series']['mean'] == 1


def test_sma_signals_use_completed_buckets_and_reset_after_gaps():
    sma=rr.MovingAverages(dict(timeframe='3m',fast=2,slow=3))
    closes=[3,2,1,7]
    for i,close in enumerate(closes):
        assert sma.update(i*3*rr.MINUTE,999,False) is None
        assert sma.update((i*3+1)*rr.MINUTE,999,False) is None
        current=sma.update((i*3+2)*rr.MINUTE,close,False)
    assert current == dict(sma_fast=4,sma_slow=10/3,sma_cross_up=1,sma_cross_down=0)
    assert sma.update(13*rr.MINUTE,999,True) is None
    assert sma.update(14*rr.MINUTE,999,False) is None


def test_selected_level_is_never_used_before_confirmation():
    rule, fields = rr.normalize(json.dumps({'kind':'strategy','side':'long', 'level':{'price':100,'available_ms':3*rr.MINUTE},
                                            'when':['level_cross_up','==',1]}))
    closes=[99,101,99,101,102]
    rows=[bar(t*rr.MINUTE,c,c+0.2,c-0.2,c) for t,c in enumerate(closes)]
    trades=[]
    rr.run(rows,rule,fields,trades.append)
    assert [t['entry_ms'] for t in trades] == [4*rr.MINUTE]


def test_wide_regime_uses_only_previous_complete_utc_day():
    d=rr.DailyRange()
    for i in range(1440):
        assert d.update(i*rr.MINUTE,100,107,99) is None
    assert d.update(rr.DAY,100,200,40) == 8
    assert d.update(rr.DAY+rr.MINUTE,100,250,10) == 8
    assert d.update(2*rr.DAY,100,101,99) is None
