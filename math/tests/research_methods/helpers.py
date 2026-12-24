import math
import random

from math_research_methods import default_registry
from math_research_methods.engine import run_method


def method_series(name, inputs, **params):
    spec = default_registry().get(name)
    return run_method(spec, inputs, spec.resolve(params))


def method_at(name, inputs, **params):
    return method_series(name, inputs, **params)[-1]


def ar1(n, phi, seed=0, sigma=1.0):
    rng = random.Random(seed)
    x, out = 0.0, []
    for _ in range(n):
        x = phi * x + rng.gauss(0, sigma)
        out.append(x)
    return out


def walk(n, seed=0, vol=0.002, start=100.0):
    rng = random.Random(seed)
    p, out = start, []
    for _ in range(n):
        p *= math.exp(rng.gauss(0, vol))
        out.append(p)
    return out


def history(symbol="BTCUSDT", n=600, seed=0, start_ms=0, aggregates=True):
    rng = random.Random(f"{symbol}{seed}")
    price, rows, aggs = 100.0, [], []
    for i in range(n):
        opened = price
        price *= math.exp(0.001 * math.sin(i / 6) + rng.gauss(0, 0.001))
        rows.append(dict(open_time=start_ms + i * 60000, open=str(opened), high=str(max(opened, price) * 1.001),
                         low=str(min(opened, price) * 0.999), close=str(price), volume="3"))
        aggs.append(dict(open_time=start_ms + i * 60000, buy_volume=str(1 + rng.random()),
                         sell_volume=str(1 + rng.random()), trade_count=5))
    return dict(schema="math.backtest.market-history.v1", symbol=symbol, start_ms=start_ms,
                end_ms=start_ms + (n - 1) * 60000, candles_1m=rows,
                trade_aggregates_1m=aggs if aggregates else [], derivatives=[])
