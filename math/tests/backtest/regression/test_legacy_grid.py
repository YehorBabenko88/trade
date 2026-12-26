from math_backtest.strategies.builtin.legacy_grid import BacktestConfig,close_trade
def test_long_tp_math_includes_both_side_fees():
    c=BacktestConfig(); t=close_trade('LONG',100,101.5,'TP',c)
    assert round(t.gross_pnl,8)==1.5
    assert round(t.fees,8)==round((100+101.5)*c.taker_fee,8)
    assert t.net_pnl<t.gross_pnl
def test_short_sl_math():
    t=close_trade('SHORT',100,101,'SL')
    assert round(t.gross_pnl,8)==-1.0 and t.reason=='SL'


def test_a_period_the_history_begins_inside_gives_no_level():
    """The journal starts on 25 March 2020 at 10:36: the rest of that hour, day, month and year were taken for whole periods."""
    from math_backtest.strategies.builtin.legacy_grid import MinuteCandle,MultiTimeframeAggregator
    minute,hour=60_000,3_600_000
    start=1_767_225_600_000                            # 2026-01-01 00:00 UTC
    def levels(first,hours):
        agg=MultiTimeframeAggregator()
        return [(s.timeframe,s.level_type,(s.source_start-start)//hour)
                for ts in range(first,start+hours*hour+1,minute) for s in agg.push(MinuteCandle(ts,100,101,99,100))]
    assert levels(start+36*minute,2)==[('1H','HIGH',1),('1H','LOW',1)]
    assert levels(start,1)==[('1H','HIGH',0),('1H','LOW',0)]
    assert [x for x in levels(start+36*minute,48) if x[0]=='1D']==[('1D','HIGH',24),('1D','LOW',24)]
