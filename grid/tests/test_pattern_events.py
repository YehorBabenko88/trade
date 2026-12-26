"""Stored pattern events: live recorder, history replay, book and level-touch job.

Every write is idempotent and a restart continues the same series.
"""
import asyncio
import json
import os
import random
import uuid
from datetime import date, datetime, timedelta, timezone

import pytest

from grid import pattern_events as pe
from grid.history_analysis import HistoryAnalysis

SYMBOL = "BTCUSDT"
DAY1 = date(2024, 3, 1)
T0 = datetime(2024, 3, 1, tzinfo=timezone.utc)
TEST_LOCK = 0x7E580000 + os.getpid() % 0xFFFF


@pytest.fixture
def env():
    dsn = os.environ.get("POSTGRES_DSN")
    if not dsn:
        pytest.skip("POSTGRES_DSN required for pattern event tests")
    import asyncpg
    from grid.db import Database
    from grid.migrations import apply_migrations
    from grid.retention import ensure_retention_schema
    from grid.runtime_gate import ensure_runtime_gate, set_runtime_state

    schema = "patterns_" + uuid.uuid4().hex[:10]
    loop = asyncio.new_event_loop()

    async def setup():
        admin = await asyncpg.connect(dsn)
        await admin.execute(f'CREATE SCHEMA "{schema}"')
        await admin.close()

        async def search_path(conn):
            await conn.execute(f'SET search_path TO "{schema}"')
        pool = await asyncpg.create_pool(dsn, min_size=1, max_size=4, setup=search_path)
        db = Database(); db.pool = pool
        await db.ensure_schema()
        await apply_migrations(pool)
        await ensure_retention_schema(pool)
        await ensure_runtime_gate(pool)
        await set_runtime_state(pool, "ACTIVE", "test")
        return pool

    pool = loop.run_until_complete(setup())
    yield loop, pool

    async def teardown():
        await pool.close()
        admin = await asyncpg.connect(dsn)
        await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await admin.close()
    loop.run_until_complete(teardown())
    loop.close()


def minutes(n, seed=1, start=T0):
    rnd = random.Random(seed)
    p, out = 100.0, []
    for i in range(n):
        o = p
        p = max(1.0, p + rnd.gauss(0, 0.3))
        h, l = max(o, p) + abs(rnd.gauss(0, .2)), min(o, p) - abs(rnd.gauss(0, .2))
        levels = [{"price": k / 4, "buy_volume": round(rnd.random() * 5, 3), "sell_volume": round(rnd.random() * 5, 3)}
                  for k in range(int(l * 4), int(h * 4) + 1)]
        b = sum(x["buy_volume"] for x in levels); s = sum(x["sell_volume"] for x in levels)
        out.append({"symbol": SYMBOL, "ts": start + timedelta(minutes=i), "open": round(o, 4), "high": round(h, 4),
                    "low": round(l, 4), "close": round(p, 4), "buy_volume": b, "sell_volume": s, "delta": b - s,
                    "trade_count": 10, "poc_price": None, "levels": levels})
    return out


async def store(pool, rows, quality="GOOD"):
    await pool.executemany("""INSERT INTO candles_1m(symbol,ts,open,high,low,close,buy_volume,sell_volume,delta,
      trade_count,quality_status,quality_reasons) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,'[]'::jsonb)""",
                           [(r["symbol"], r["ts"], r["open"], r["high"], r["low"], r["close"], r["buy_volume"],
                             r["sell_volume"], r["delta"], r["trade_count"], quality) for r in rows])
    await pool.executemany("""INSERT INTO footprint_1m(symbol,ts,price,buy_volume,sell_volume,delta,volume,
      buy_count,sell_count) VALUES($1,$2,$3,$4,$5,$6,$7,1,1)""",
                           [(r["symbol"], r["ts"], x["price"], x["buy_volume"], x["sell_volume"],
                             x["buy_volume"] - x["sell_volume"], x["buy_volume"] + x["sell_volume"])
                            for r in rows for x in r["levels"]])


async def all_events(pool, where="true"):
    return [tuple(r) for r in await pool.fetch(f"""SELECT tf,ts,pattern,direction,price,known_at
      FROM pattern_events WHERE {where} ORDER BY 1,2,3,4,5""")]


def test_recorder_stores_every_timeframe_once_and_a_restart_continues_the_series(env):
    loop, pool = env
    rows = minutes(2 * 1440 + 30)

    async def scenario():
        await store(pool, rows)
        rec = pe.PatternRecorder(pool)
        for r in rows:
            await rec.on_candle(r)
        first = await all_events(pool)
        assert {x[0] for x in first} == {"1m", "5m", "15m", "1h", "4h", "1d"}
        assert all(x[5] > x[1] for x in first)
        # Recalculation is idempotent.
        rec2 = pe.PatternRecorder(pool)
        for r in rows:
            await rec2.on_candle(r)
        assert await all_events(pool) == first

        # A restart in the middle of an hour: the new recorder warms closed bars
        # and the open bars from candles_1m and continues with the same candle
        # patterns (footprint ones need the whole bar and are skipped for the
        # bars that were open at the restart).
        await pool.execute("DELETE FROM pattern_events")
        cut = 1440 + 95
        a = pe.PatternRecorder(pool)
        for r in rows[:cut]:
            await a.on_candle(r)
        b = pe.PatternRecorder(pool)
        for r in rows[cut:]:
            await b.on_candle(r)
        resumed = await all_events(pool, "pattern IN ('engulfing','pin_bar','inside_bar','outside_bar',"
                                         "'range_expansion','three_bar_reversal','swing_high','swing_low')")
        expect = [x for x in first if x[2] in ('engulfing', 'pin_bar', 'inside_bar', 'outside_bar',
                                              'range_expansion', 'three_bar_reversal', 'swing_high', 'swing_low')]
        assert resumed == expect
    loop.run_until_complete(scenario())


def test_history_replay_records_patterns_with_footprint_and_is_idempotent(env):
    loop, pool = env
    rows = minutes(1440 + 120)

    async def scenario():
        await pool.execute("INSERT INTO trade_archive_discovery(symbol,status) VALUES($1,'done')", SYMBOL)
        await store(pool, rows, quality="ARCHIVE")
        for d in (DAY1, DAY1 + timedelta(days=1)):
            await pool.execute("INSERT INTO trade_archive_backfill(symbol,archive_date,status) VALUES($1,$2,'done')",
                               SYMBOL, d)
            await pool.execute("""INSERT INTO archive_compaction_manifests(symbol,archive_date,source_sha256,
              source_rows,derived_candles,derived_footprint_rows,status) VALUES($1,$2,'x',1,1,1,'VERIFIED')""", SYMBOL, d)
        now = T0 + timedelta(days=5)
        job = HistoryAnalysis(pool, batch=700, lock_key=TEST_LOCK)
        while (await job.run_once(now))[SYMBOL][0]:
            pass
        got = await all_events(pool)
        assert {x[0] for x in got} >= {"1m", "5m", "15m", "1h", "4h", "1d"}
        # Cluster patterns come from the footprint the replay attached.
        assert any(x[2] == "stacked_imbalance" for x in got)
        assert any(x[2] == "hvn" for x in got)
        # The same minutes through the live recorder give the same events: one
        # pipeline for history and live.
        live = pe.PatternRecorder(pool, buffered=True)
        for r in rows:
            await live.on_candle(r)
        assert sorted((r[1], r[2], r[3], r[4], r[5]) for r in live.rows) == \
            sorted((x[0], x[1], x[2], x[3], x[4]) for x in got)
        # A full replay from scratch adds nothing.
        await pool.execute("DELETE FROM history_analysis_state")
        job = HistoryAnalysis(pool, batch=5000, lock_key=TEST_LOCK)
        while (await job.run_once(now))[SYMBOL][0]:
            pass
        assert await all_events(pool) == got
    loop.run_until_complete(scenario())


# --- book and level touches --------------------------------------------------

def ladder(best_bid, wall=None, n=15, step=0.5, qty=1.0):
    bids = [[best_bid - i * step, qty] for i in range(n)]
    asks = [[best_bid + step + i * step, qty] for i in range(n)]
    if wall:
        side, price, q = wall
        for row in (bids if side == "bid" else asks):
            if row[0] == price:
                row[1] = q
    return bids, asks


async def book_events(pool, start, seconds, wall_at):
    rows = []
    for i in range(seconds):
        t = start + timedelta(seconds=i)
        bids, asks = ladder(100.0, wall_at(i))
        rows.append((SYMBOL, t, "orderbook_snapshot", json.dumps({"book": {"bids": bids, "asks": asks}})))
    await pool.executemany("""INSERT INTO market_events(symbol,event_ts,event_type,payload)
      VALUES($1,$2,$3,$4::jsonb)""", rows)


class Clock:
    def __init__(self, now):
        self.value = now

    def __call__(self):
        return self.value


async def allowed(pool):
    return True, []


def test_book_job_finds_pulled_and_eaten_walls_once(env):
    loop, pool = env
    now = T0 + timedelta(hours=1)

    async def scenario():
        await pool.execute("INSERT INTO trade_archive_discovery(symbol,status) VALUES($1,'done')", SYMBOL)
        start = T0 + timedelta(minutes=20)
        # A bid wall at 97 for 30 s, gone without trades (pulled); an ask wall at
        # 102 for 30 s in the next minute, gone with 40 traded at 102 (eaten).
        await book_events(pool, start, 120, lambda i: ("bid", 97.0, 20.0) if i < 30 else
                          ("ask", 102.0, 20.0) if 60 <= i < 90 else None)
        await pool.execute("""INSERT INTO footprint_1m(symbol,ts,price,buy_volume,sell_volume,delta,volume,buy_count,
          sell_count) VALUES($1,$2,102,40,0,40,40,1,1)""", SYMBOL, start + timedelta(minutes=1))
        job = pe.PatternJob(pool, lock_key=TEST_LOCK, guard=allowed, now=Clock(now))
        await job.run_once()
        got = await all_events(pool, "tf='book' AND pattern<>'book_imbalance'")
        assert [(x[2], x[3], float(x[4])) for x in got if x[2] != "wall"] == [
            ("pulled_wall", -1, 97.0), ("eaten_wall", 1, 102.0)]
        assert all(x[5] == x[1] + timedelta(minutes=1) for x in got)
        await pool.execute("DELETE FROM pattern_job_state")
        await job.run_once()
        assert await all_events(pool, "tf='book' AND pattern<>'book_imbalance'") == got
    loop.run_until_complete(scenario())


def test_paused_guard_stops_the_job_before_any_symbol(env):
    loop, pool = env

    async def paused(pool):
        return False, ["runtime_gate"]

    async def scenario():
        await pool.execute("INSERT INTO trade_archive_discovery(symbol,status) VALUES($1,'done')", SYMBOL)
        job = pe.PatternJob(pool, lock_key=TEST_LOCK, guard=paused, now=Clock(T0 + timedelta(hours=1)))
        assert await job.run_once() == {}
        assert await pool.fetchval("SELECT count(*) FROM pattern_job_state") == 0
    loop.run_until_complete(scenario())


def test_touch_job_joins_level_book_and_outcome(env):
    loop, pool = env
    touch = T0 + timedelta(minutes=30)

    async def scenario():
        await pool.execute("INSERT INTO trade_archive_discovery(symbol,status) VALUES($1,'done')", SYMBOL)
        bars = []
        for i in range(120):
            t = T0 + timedelta(minutes=i)
            if i < 30:
                c = 101 - i * (1.0 / 30)            # down to the level at 100
            else:
                c = 100.1 + (i - 30) * 0.1          # bounce
            bars.append((SYMBOL, t, c, c + .1, min(c, 100.0) - .02 if i == 30 else c - .1, c, 2, 1, 1, 5))
        await pool.executemany("""INSERT INTO candles_1m(symbol,ts,open,high,low,close,buy_volume,sell_volume,delta,
          trade_count,quality_status,quality_reasons) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,'GOOD','[]'::jsonb)""",
                               bars)
        await pool.execute("""INSERT INTO historical_levels(symbol,timeframe,level_kind,source_ts,price,available_ts)
          VALUES($1,'1H','LOW',$2,100,$3)""", SYMBOL, T0 - timedelta(hours=2), T0 - timedelta(hours=1))
        await pool.execute("""INSERT INTO level_events(symbol,timeframe,level_kind,source_ts,level_price,event_ts,
          event_type) VALUES($1,'1H','LOW',$2,100,$3,'APPROACH')""", SYMBOL, T0 - timedelta(hours=2), touch)
        await book_events(pool, touch - timedelta(seconds=60), 61, lambda i: ("bid", 100.0, 25.0))
        job = pe.PatternJob(pool, lock_key=TEST_LOCK, guard=allowed, now=Clock(T0 + timedelta(hours=3)))
        await job.run_once()
        row = await pool.fetchrow("SELECT * FROM pattern_events WHERE pattern='level_touch'")
        f = json.loads(row["features"])
        assert row["tf"] == "1H" and row["ts"] == touch and row["direction"] == 1
        assert row["known_at"] == touch + timedelta(minutes=pe.TOUCH_HORIZON + 1)
        assert f["outcome"] == "BOUNCE" and f["from_side"] == 1
        assert f["book"]["snapshots"] == 61
        assert [(w["side"], w["price"]) for w in f["book"]["walls"]] == [("bid", 100.0)]
        assert "1H" in f["confluence"]["timeframes"] and "round" in f["confluence"]["sources"]
        await pool.execute("DELETE FROM pattern_job_state")
        await job.run_once()
        assert await pool.fetchval("SELECT count(*) FROM pattern_events WHERE pattern='level_touch'") == 1
    loop.run_until_complete(scenario())


def test_touch_job_reads_the_retained_book_archive_when_there_is_no_live_book(env, tmp_path):
    import zipfile
    from grid.orderbook_archive_store import archive_path
    loop, pool = env
    touch = T0 + timedelta(minutes=30)
    path = archive_path(tmp_path, SYMBOL, DAY1)
    path.parent.mkdir(parents=True)
    t_ms = int(touch.timestamp() * 1000)
    bids, asks = ladder(100.0, ("bid", 100.0, 25.0))
    lines = [json.dumps({"type": "snapshot", "ts": t_ms - 400_000, "data": {"b": bids, "a": asks}})]
    lines += [json.dumps({"type": "delta", "ts": t_ms - 300_000 + i * 1000, "data": {"b": [], "a": []}})
              for i in range(301)]
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(f"2024-03-01_{SYMBOL}_ob500.data", "\n".join(lines) + "\n")

    async def scenario():
        await pool.execute("INSERT INTO trade_archive_discovery(symbol,status) VALUES($1,'done')", SYMBOL)
        bars = [(SYMBOL, T0 + timedelta(minutes=i), 101 - i / 30 if i < 30 else 100.1 + (i - 30) * .1,
                 (101 - i / 30 if i < 30 else 100.1 + (i - 30) * .1) + .1, 99.98 if i == 30 else
                 (101 - i / 30 if i < 30 else 100.1 + (i - 30) * .1) - .1,
                 101 - i / 30 if i < 30 else 100.1 + (i - 30) * .1, 2, 1, 1, 5) for i in range(120)]
        await pool.executemany("""INSERT INTO candles_1m(symbol,ts,open,high,low,close,buy_volume,sell_volume,delta,
          trade_count,quality_status,quality_reasons) VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,'ARCHIVE','[]'::jsonb)""",
                               bars)
        await pool.execute("""INSERT INTO level_events(symbol,timeframe,level_kind,source_ts,level_price,event_ts,
          event_type) VALUES($1,'4H','LOW',$2,100,$3,'APPROACH')""", SYMBOL, T0 - timedelta(hours=4), touch)
        job = pe.PatternJob(pool, lock_key=TEST_LOCK, guard=allowed, now=Clock(T0 + timedelta(hours=3)),
                            archive_root=str(tmp_path))
        await job.run_once()
        f = json.loads(await pool.fetchval("SELECT features FROM pattern_events WHERE pattern='level_touch'"))
        assert f["outcome"] == "BOUNCE" and f["book_source"] == "orderbook_archive"
        assert f["book"]["snapshots"] == 301
        assert [(w["side"], w["price"]) for w in f["book"]["walls"]] == [("bid", 100.0)]
    loop.run_until_complete(scenario())
