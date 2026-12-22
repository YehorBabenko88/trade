from datetime import datetime, timezone, timedelta
from decimal import Decimal as D
from terminan.companion.core import Candle, Trade, new_minute, untouched_levels, RollingFlow, price_bucket
from terminan.companion.runtime import Runtime

T = datetime(2026, 10, 15, 12, 0, tzinfo=timezone.utc)

def trade(second, price, size="1", side="Buy"):
    return Trade("BTCUSDT", T + timedelta(seconds=second), D(price), D(size), side)

def test_bucket():
    assert price_bucket(D("1.234"), D("0.01")) == D("1.23")

def test_poc_tie_nearest_close():
    m = new_minute(trade(0, "100"), D("1"))
    m.add(trade(1, "101"))
    assert m.poc == D("101")

def test_levels_wick_touch_invalidates():
    candles = [Candle(T, D("101"), D("99"), D("100"), D("100")),
               Candle(T + timedelta(days=1), D("102"), D("99"), D("100"), D("101"))]
    levels = untouched_levels(candles, "D1")
    assert {(l.kind, l.price) for l in levels} == {("high", D("102")), ("low", D("99"))}

def test_flow_wall_ratio():
    flow = RollingFlow()
    flow.add(trade(1, "10", "100"))
    score = flow.wall_score(D("10"), D("100"), T + timedelta(seconds=2))
    assert score["ratios"][60] == D("1")

def test_runtime_gap_disables_poc_reference():
    class Dummy: pass
    r = Runtime(Dummy(), Dummy())
    r.symbols = ["BTCUSDT"]
    def message(s, price):
        t = T + timedelta(seconds=s)
        return {"Type":"trade_update", "Data":{"ticker":"BTCUSDT", "trades":[{
            "price":price, "size":"1", "side":"Buy", "time":t.isoformat()}]}}
    r.paper.enabled = True
    r.receive(message(0, "100"))
    r.receive(message(130, "103"))  # minute 0 never closed contiguously: gap
    assert r.receive(message(131, "103")) == []
    assert r.paper.positions == {}
