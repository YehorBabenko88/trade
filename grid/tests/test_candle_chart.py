"""Candle patterns of a chart window: closed candles only, the same whatever the window, longer timeframes, bounds."""
import random
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from fastapi import HTTPException

from grid import candle_chart as cc
from grid.pattern_library import candle_patterns
from tests.test_history_analysis import env  # noqa: F401  (disposable schema)

T0 = datetime(2025, 1, 6, tzinfo=timezone.utc)
MS = int(T0.timestamp() * 1000)
MIN = 60_000


def walk(n, seed=1):
    rng, px, out = random.Random(seed), 100.0, []
    for i in range(n):
        o, c = px, px + rng.gauss(0, 1)
        out.append({"t": MS + i * MIN, "o": o, "h": max(o, c) + abs(rng.gauss(0, .7)), "l": min(o, c) - abs(rng.gauss(0, .7)), "c": c, "closed": True})
        px = c
    return out


def test_patterns_agree_with_the_library_and_do_not_depend_on_the_window():
    rows = walk(300)
    found = cc.find(rows, "1m", MS)
    bars = [{"open": r["o"], "high": r["h"], "low": r["l"], "close": r["c"]} for r in rows]
    want = [(i, p.pattern, p.direction) for i in range(cc.WARMUP, 300) for p in candle_patterns(bars[:i + 1])]
    assert [((e["t"] - MS) // MIN, e["pattern"], e["direction"]) for e in found] == want and len(want) > 50
    assert {e["pattern"] for e in found} >= {"pin_bar", "engulfing", "inside_bar", "outside_bar", "three_bar_reversal"}
    late = cc.find(rows[100:], "1m", MS + 120 * MIN)
    assert late == [e for e in found if e["t"] >= MS + 120 * MIN]
    three = next(e for e in found if e["pattern"] == "three_bar_reversal")
    k = (three["t"] - MS) // MIN
    assert three["from_ms"] == three["t"] - 2 * MIN and three["known_ms"] == three["t"] + MIN
    assert three["high"] == max(r["h"] for r in rows[k - 2:k + 1]) and three["low"] == min(r["l"] for r in rows[k - 2:k + 1])


def test_open_candles_and_gaps_give_nothing():
    rows = walk(60)
    e = cc.find(rows, "1m", MS)[-1]
    k = (e["t"] - MS) // MIN
    assert all(x["t"] < e["t"] for x in cc.find([*rows[:k], {**rows[k], "closed": False}], "1m", MS))
    assert all(x["t"] < e["t"] for x in cc.find([*rows[:k - 1], rows[k]], "1m", MS))


def test_route(env):
    loop, pool = env

    async def go():
        rows = walk(600)
        await pool.executemany("""INSERT INTO candles_1m(symbol,ts,open,high,low,close,buy_volume,sell_volume,delta,trade_count,quality_status)
          VALUES('BTCUSDT',$1,$2,$3,$4,$5,1,1,0,2,'GOOD')""",
                               [(T0 + timedelta(minutes=i), *(Decimal(repr(r[k])) for k in "ohlc")) for i, r in enumerate(rows)])
        route, = [r.endpoint for r in cc.build_router(lambda: pool, lambda t: None).routes]
        d = await route("BTCUSDT", "1m", MS + 300 * MIN, MS + 600 * MIN, "")
        assert d["trading_authorized"] is False and d["longer"] == ["15m", "1h"]
        own = [e for e in d["events"] if e["tf"] == "1m"]
        assert [(e["t"], e["pattern"]) for e in own] == [(e["t"], e["pattern"]) for e in cc.find(rows, "1m", MS + 300 * MIN)]
        assert {e["tf"] for e in d["events"]} >= {"1m", "15m"}
        assert all(e["known_ms"] <= MS + 600 * MIN for e in d["events"])
        # the 15m candle that is open at the end of the data is not judged
        part = await cc.read(pool, "BTCUSDT", "1m", MS + 500 * MIN, MS + 610 * MIN)
        assert all(e["known_ms"] <= MS + 600 * MIN for e in part["events"])
        for args, code in ((("2m", MS, MS + 1), "INVALID_TIMEFRAME"), (("5m", MS, MS), "INVALID_WINDOW"), (("5m", 0, MS), "WINDOW_TOO_LONG")):
            with pytest.raises(HTTPException) as e:
                await route("BTCUSDT", *args, "")
            assert e.value.detail["error"] == code

        def deny(token):
            raise HTTPException(401, "unauthorized")
        closed, = [r.endpoint for r in cc.build_router(lambda: pool, deny).routes]
        with pytest.raises(HTTPException) as e:
            await closed("BTCUSDT", "1m", MS, MS + MIN, "wrong")
        assert e.value.status_code == 401

    loop.run_until_complete(go())
