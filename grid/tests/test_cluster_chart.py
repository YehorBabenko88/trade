"""Cluster patterns of a chart window: own ones, zones of longer timeframes, bounds."""
import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from grid import cluster_chart as cc
from grid.cluster_history import EVENT_SQL
from tests.test_history_analysis import env  # noqa: F401  (disposable schema)

T0 = datetime(2025, 1, 6, tzinfo=timezone.utc)
MS = int(T0.timestamp() * 1000)
HOUR = 3_600_000


def test_own_and_longer_timeframes():
    assert cc.timeframes("5m") == ("5m", ["15m", "1h"]) and cc.timeframes("1m") == (None, ["5m", "15m"])
    assert cc.timeframes("30m") == (None, ["1h", "4h"]) and cc.timeframes("4h") == ("4h", ["1d"])


def test_window_and_knowledge(env):
    loop, pool = env

    async def go():
        async def add(tf, minute, width, pattern="absorption"):
            t = T0 + timedelta(minutes=minute)
            await pool.execute(EVENT_SQL, "BTCUSDT", tf, t, pattern, 1, 100.0, 2.0, json.dumps({"lo": 99.0}), t + timedelta(minutes=width), 1)
        await add("15m", 0, 15)
        await add("15m", 120, 15)                       # after the window
        await add("1h", -60, 60)                        # known at the start: a zone in the window
        await add("1h", 0, 60)                          # closes with the window
        await add("4h", 0, 240)                         # not known yet at the end of the window
        await add("4h", -48 * 60 - 240, 240)            # its zone ended long ago
        await add("5m", 0, 5)                           # shorter than the chart
        await pool.execute("""INSERT INTO cluster_pattern_stats(symbol,tf,pattern,direction,horizon_minutes,events,mean_bps,rules_version)
          VALUES('BTCUSDT','1h','absorption',1,240,50,1.5,1),('BTCUSDT','1d','absorption',1,240,50,1.5,1)""")
        route, = [r.endpoint for r in cc.build_router(lambda: pool, lambda t: None).routes]
        d = await route("BTCUSDT", "15m", MS, MS + HOUR, "")
        assert d["trading_authorized"] is False and d["own"] == "15m" and d["longer"] == ["1h", "4h"]
        assert [(e["tf"], (e["t"] - MS) // 60_000) for e in d["events"]] == [("15m", 0), ("1h", -60), ("1h", 0)]
        assert d["events"][0]["known_ms"] == MS + 900_000 and d["events"][0]["features"] == {"lo": 99.0}
        assert [s["tf"] for s in d["stats"]] == ["1h"]
        for args, code in ((("2m", MS, MS + 1), "INVALID_TIMEFRAME"), (("5m", MS, MS), "INVALID_WINDOW"),
                           (("5m", 0, MS), "WINDOW_TOO_LONG")):
            with pytest.raises(HTTPException) as e:
                await route("BTCUSDT", *args, "")
            assert e.value.detail["error"] == code

        def deny(token):
            raise HTTPException(401, "unauthorized")
        closed, = [r.endpoint for r in cc.build_router(lambda: pool, deny).routes]
        with pytest.raises(HTTPException) as e:
            await closed("BTCUSDT", "15m", MS, MS + HOUR, "wrong")
        assert e.value.status_code == 401

    loop.run_until_complete(go())
