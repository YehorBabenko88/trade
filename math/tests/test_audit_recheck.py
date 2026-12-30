from datetime import datetime, timedelta, timezone

from strategy_audit.recheck import faults

T = datetime(2024, 1, 1, tzinfo=timezone.utc)


def row(**k):
    r = dict(sid="smart_money", v="V", side="LONG", t0=T, entry=100., t1=T + timedelta(minutes=5), out=102., why="TP", tp=102., sl=99., notional=100., gross=2., fees=.1, net=1.9,
             lo0=99.9, hi0=100.1, lo1=101, hi1=102.5, low=99.5, high=101.9)
    r.update(k)
    return tuple(r.values())


def test_a_right_trade_passes_and_each_fault_is_named():
    assert faults(row()) == []
    assert faults(row(net=2.)) == ["net = gross - costs"]
    assert faults(row(gross=3., net=2.9)) == ["gross follows from the prices"]
    assert faults(row(lo0=101., hi0=102.)) == ["entry price was on the market"]
    assert faults(row(lo0=98., hi0=99.)) == []                  # dearer than the market: cautious
    assert faults(row(hi1=101.5)) == ["exit price was on the market"]
    assert faults(row(low=98.)) == ["no stop passed before the exit"]
    assert faults(row(high=103.)) == ["no target passed before the exit"]
    assert faults(row(low=98., sid="moving_exits")) == []
    assert faults(row(low=98., sl=None, tp=None)) == []
