"""An untouched POC or level stays under watch at any age, and late minutes are looked at."""
import os
import random
from datetime import datetime, timedelta, timezone

import pytest

from grid.historical_levels import HistoricalLevelTracker
from grid.poc_lifecycle import NAKED, PocLifecycleTracker
from grid.untouched import LevelSweep, PocSweep, reconcile

T0 = datetime(2026, 1, 5, tzinfo=timezone.utc)


def walk(n, seed=3):
    r, p, out = random.Random(seed), 1000.0, []
    for i in range(n):
        o = p
        p = max(500.0, p + r.gauss(0, 1.5))
        out.append((T0 + timedelta(minutes=i), o, max(o, p) + abs(r.gauss(0, .5)), min(o, p) - abs(r.gauss(0, .5)), p))
    return out


def test_an_old_untouched_poc_is_never_forgotten():
    t = PocLifecycleTracker(max_open=50)
    old = t.register("X", T0, 2000.0, 1000.0)
    for ts, *bar in walk(3000)[1:]:
        t.observe("X", ts, *bar)
        t.register("X", ts, bar[3], bar[3])
    levels = t.open["X"]
    assert old in levels and old.status == NAKED
    assert sum(x.first_touch_ts is not None for x in levels) <= 56        # the others stay bounded
    t.observe("X", T0 + timedelta(days=30), 1990.0, 2001.0, 1980.0, 1995.0)
    assert old.first_touch_ts == T0 + timedelta(days=30)


def test_the_sweeps_agree_with_the_trackers():
    bars = walk(4000)
    t = PocLifecycleTracker(max_open=10**6)
    pocs = {}
    for ts, o, h, l, c in bars:
        t.observe("X", ts, o, h, l, c)
        pocs[ts] = t.register("X", ts, (h + l) / 2, c)
    sweep, found = PocSweep([(ts, x.price) for ts, x in pocs.items()]), {}
    for bar in bars:
        found.update({x[0]: x[1:] for x in sweep.minute(*bar)})
    assert {k for k, x in pocs.items() if x.first_touch_ts} == set(found) and len(found) > 3000
    for k, (_, ts, minutes, kind, _cross) in found.items():
        assert (ts, minutes, kind) == (pocs[k].first_touch_ts, pocs[k].first_touch_minutes, pocs[k].first_touch_kind)

    levels = [(bars[i][0], bars[i - 1][4] * (1 + d), ("1H" if abs(d) < .01 else "4H", "HIGH" if d > 0 else "LOW", bars[i][0]))
              for i in range(10, 3900, 40) for d in (.004, -.004, .02, -.02)]
    truth = {}
    for at, price, key in levels:
        tr = HistoricalLevelTracker()
        before = next(b for b in reversed(bars) if b[0] < at)
        tr.prev_close["X"] = before[4]
        level = tr.register("X", *key, price, "RESISTANCE" if key[1] == "HIGH" else "SUPPORT")
        for ts, *bar in bars:
            if ts >= at:
                tr.observe("X", ts, *bar, {})
                if level.cross_ts:
                    truth[key] = level.cross_ts
                    break
    sweep, got = LevelSweep(levels), {}
    for bar in bars:
        for key, cross, final in sweep.minute(*bar):
            got[key] = cross
            assert final is None or final >= cross + timedelta(minutes=1)
    got.update({key: cross for key, cross, _ in sweep.rest()})
    assert len(got) > 50
    assert got == truth


@pytest.mark.skipif(not os.environ.get("POSTGRES_DSN"), reason="POSTGRES_DSN required")
def test_minutes_that_came_late_correct_the_database():
    import asyncio

    import asyncpg

    from grid.db import Database
    from grid.derived_pipeline import DerivedPipeline
    from grid.migrations import apply_migrations
    from grid.retention import ensure_retention_schema

    async def scenario():
        name = "untouched_test"
        admin = await asyncpg.connect(os.environ["POSTGRES_DSN"])
        await admin.execute(f"DROP SCHEMA IF EXISTS {name} CASCADE; CREATE SCHEMA {name}")
        pool = await asyncpg.create_pool(os.environ["POSTGRES_DSN"], min_size=1, max_size=3, server_settings={"search_path": name})
        try:
            db = Database()
            db.pool = pool
            await db.ensure_schema()
            await ensure_retention_schema(pool)
            await apply_migrations(pool)
            now = T0 + timedelta(minutes=600)
            await pool.execute("""INSERT INTO poc_lifecycle(symbol,source_ts,poc_price) VALUES('X',$1,1010),('X',$2,2000)""",
                               T0, T0 + timedelta(minutes=1))
            await pool.execute("""INSERT INTO historical_levels(symbol,timeframe,level_kind,source_ts,price,available_ts)
              VALUES('X','1H','HIGH',$1,1020,$1),('X','1H','LOW',$1,900,$1),('X','4H','HIGH',$1,1030,$1)""", T0)
            # An hour the PC slept through: up through 1010 and 1020 for good, one close above 1030, back.
            path = [1000, 1005, 1015, 1025, 1026, 1035, 1026, 1001]
            for i, (o, c) in enumerate(zip(path, path[1:])):
                await pool.execute("INSERT INTO ohlcv_1m(symbol,ts,open,high,low,close,volume) VALUES('X',$1,$2,$3,$4,$5,1)",
                                   T0 + timedelta(minutes=10 + i), o, max(o, c), min(o, c), c)
            assert await reconcile(pool, "X", now) == (1, 2)
            assert await reconcile(pool, "X", now) == (0, 0)
            poc = await pool.fetch("SELECT status,first_touch_ts,first_touch_minutes,cross_ts FROM poc_lifecycle ORDER BY source_ts")
            assert tuple(poc[0]) == ("CROSSED", T0 + timedelta(minutes=11), 11, T0 + timedelta(minutes=11))
            assert poc[1]["status"] == "NAKED" and poc[1]["first_touch_ts"] is None
            lv = {(r["timeframe"], r["level_kind"]): (r["first_cross_ts"], r["active"]) for r in
                  await pool.fetch("SELECT * FROM historical_levels")}
            assert lv == {("1H", "HIGH"): (T0 + timedelta(minutes=12), False), ("1H", "LOW"): (None, True),
                          ("4H", "HIGH"): (T0 + timedelta(minutes=14), True)}
            # The live tracker sees the POC later: the earlier touch stays.
            p = DerivedPipeline(pool)
            await p.restore_symbol("X")
            assert [x.price for x in p.poc.open["X"]] == [1010.0, 2000.0]
            x = p.poc.open["X"][0]
            x.first_touch_ts, x.first_touch_minutes, x.first_touch_kind = T0 + timedelta(hours=9), 540, "WICK_TOUCH"
            await p._persist_poc("X", x, T0 + timedelta(hours=9))
            r = await pool.fetchrow("SELECT first_touch_ts,first_touch_minutes,first_touch_kind FROM poc_lifecycle ORDER BY source_ts LIMIT 1")
            assert tuple(r) == (T0 + timedelta(minutes=11), 11, "BODY_CROSS")
        finally:
            await pool.close()
            await admin.execute(f"DROP SCHEMA {name} CASCADE")
            await admin.close()
    asyncio.run(scenario())
