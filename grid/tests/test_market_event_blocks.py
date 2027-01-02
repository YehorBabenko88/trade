"""Live market events packed into compressed blocks (grid.market_event_blocks)."""
import asyncio
import json
import time
import os
import random
import uuid
import zlib
from datetime import datetime, timedelta, timezone

import pytest

from grid import market_event_blocks as meb
from grid.book_velocity import BookVelocity
from grid.orderbook import analyze_book
from grid.orderbook_aggregates import minute_aggregates
from grid.wall_tracker import WallTracker


def synthetic(seconds, start_ms, seed=3, step_ms=250, depth=200, tick=0.1):
    """Bybit-like depth-200 book run through the live collector's analysis, as
    ``MicrostructureCollector`` stores it (plus walls and a 250 ms tape)."""
    rng = random.Random(seed)
    mid = 65000.0
    bids = {round(mid - tick * (i + 1), 1): round(rng.lognormvariate(-.5, 1.2), 3) for i in range(depth)}
    asks = {round(mid + tick * i, 1): round(rng.lognormvariate(-.5, 1.2), 3) for i in range(depth)}
    tracker, velocity, ts, out = WallTracker(), BookVelocity(), start_ms, []
    for i in range(int(seconds * 1000 / step_ms)):
        move = rng.choice([0] * 10 + [-1, 1])
        if move > 0:  # the best ask is taken and the book steps up
            p = min(asks)
            asks.pop(p)
            bids[p] = round(rng.random(), 3)
        elif move < 0:
            p = max(bids)
            bids.pop(p)
            asks[p] = round(rng.random(), 3)
        for side, desc in ((bids, True), (asks, False)):
            keys = sorted(side, reverse=desc)
            for _ in range(rng.randint(3, 15)):
                k = keys[min(len(keys) - 1, int(rng.expovariate(1 / 6)))]
                side[k] = round(max(.001, side[k] * rng.lognormvariate(0, .4)), 3)
            if rng.random() < .02:
                side[keys[rng.randint(2, 30)]] = round(rng.uniform(40, 90), 3)
            if rng.random() < .02:
                side[keys[rng.randint(2, 30)]] = .01  # a wall pulled
        m = analyze_book(list(bids.items()), list(asks.items()))
        m.update(velocity.update("BTCUSDT", ts, bids, asks))
        walls, removed = tracker.update("BTCUSDT", ts, m["walls"])
        m.update(walls=walls, update_id=1000 + i, sequence=5000 + 3 * i, cts=ts - 2,
                 _quality={"orderbook": "AVAILABLE"})
        out.append((ts, "orderbook_snapshot", m))
        for w in removed:
            out.append((ts, "liquidity_wall_removed", w))
        out.append((ts, "trade_tape_250ms", {"start_ms": ts, "trades": rng.randint(0, 3),
                                             "buy_volume": 0.0, "sell_volume": round(rng.random(), 3)}))
        ts += step_ms
    # JSON round trip: what the database gives back (tuples become lists).
    return [(t, k, json.loads(json.dumps(p))) for t, k, p in out]


def as_events(rows):
    return [{"ts_us": t * 1000, "event_type": k, "source": "bybit", "payload": p} for t, k, p in rows]


def canon(events):
    return sorted((e["ts_us"], e["event_type"], e["source"], meb._canon(e["payload"])) for e in events)


START_MS = 1_766_000_100_000 - 1_766_000_100_000 % 300_000


def test_block_round_trip_is_exact_and_compressed():
    events = as_events(synthetic(300, START_MS))
    blob, ordered = meb.encode_block(START_MS * 1000, events)
    decoded = meb.decode_block(blob)
    assert canon(decoded) == canon(events)
    # Types are kept: a float stays a float, an int an int.
    for a, b in zip(decoded, ordered):
        assert meb._canon(a["payload"]) == meb._canon(b["payload"])
    raw = sum(len(json.dumps(e["payload"])) for e in events)
    assert raw / len(blob) > 10
    doc = json.loads(zlib.decompress(blob))
    books = [r for r in doc["events"] if doc["types"][r[1]] == "orderbook_snapshot"]
    # Every book after the first is a delta of the compact form.
    assert sum(r[3] & 1 for r in books) == len(books) - 1 and all(r[3] & 2 for r in books)
    # The keyframe is compact: derived fields dropped, walls as tracker state.
    assert set(books[0][4][meb.ELIDED]) == set(meb.DERIVED) and meb.WALLS in books[0][4]


def test_round_trip_keeps_payloads_the_compact_form_cannot_rebuild():
    book = {"bids": [[100.0, 1.5], [99.5, 2]], "asks": [[100.5, 1.0], [101, 3.25]]}
    good = {"book": book, "best_bid": 100.0, "imbalance": 0.0, "walls": []}
    events = [
        {"ts_us": 1_000, "event_type": "orderbook_snapshot", "source": "bybit", "payload": good},
        # Derived field that does not match the book: stored as it is.
        {"ts_us": 2_000, "event_type": "orderbook_snapshot", "source": "bybit",
         "payload": {**good, "best_bid": 7, "bid_depth": 3.5}},
        # Int vs float price of the same value, a duplicate-looking level.
        {"ts_us": 3_000, "event_type": "orderbook_snapshot", "source": "bybit",
         "payload": {"book": {"bids": [[100, 1.0], [100.0, 2.0]], "asks": []}}},
        {"ts_us": 4_000, "event_type": "orderbook_snapshot", "source": "other", "payload": {"no_book": True}},
        {"ts_us": 4_000, "event_type": "orderbook_snapshot", "source": "bybit", "payload": [1, 2]},
        {"ts_us": 5_000, "event_type": "orderbook_snapshot", "source": "bybit",
         "payload": {"book": {"bids": "x", "asks": None}, "~e": ["spread"]}},
        {"ts_us": 6_000, "event_type": "derivatives_ticker", "source": "bybit", "payload": {"a": 1.0, "b": 1}},
        # Exact duplicate (same identity as the market_events unique index): kept once.
        {"ts_us": 6_000, "event_type": "derivatives_ticker", "source": "bybit", "payload": {"b": 1, "a": 1.0}},
    ]
    blob, ordered = meb.encode_block(0, events)
    assert len(ordered) == len(events) - 1
    assert canon(meb.decode_block(blob)) == canon(ordered)


def test_minute_aggregates_depth_imbalance_buckets_and_wall_outcomes():
    def snap(bb, ba, walls, bid_qty=1.0):
        bids = [[round(bb - .1 * i, 1), bid_qty] for i in range(20)]
        asks = [[round(ba + .1 * i, 1), 1.0] for i in range(20)]
        return {"book": {"bids": bids, "asks": asks}, "spread": round(ba - bb, 1), "walls": walls}
    wb = {"side": "bid", "price": 99.0, "qty": 50.0, "lifetime_ms": 1000}
    wa = {"side": "ask", "price": 101.5, "qty": 60.0, "lifetime_ms": 500}
    m = 60_000_000
    rows = minute_aggregates([
        (m, snap(100.0, 100.1, [wb, wa])),
        (m + 1, snap(100.0, 100.1, [wb, wa], bid_qty=3.0)),
        # bid wall vanished while price was far: pulled; ask wall vanished with the
        # best ask at its price: eaten.
        (m + 2, snap(100.0, 101.5, [])),
        (2 * m, snap(100.0, 100.1, [])),
    ], bucket_ticks=10)
    assert [r["ts_us"] for r in rows] == [m, 2 * m]
    r = rows[0]
    assert r["snapshots"] == 3 and r["bucket_size"] == 1.0
    assert r["bid_depth_open"] == 20.0 and r["bid_depth_max"] == 60.0 and r["bid_depth_close"] == 20.0
    assert r["bid_depth_avg"] == pytest.approx(100 / 3)
    # Within 0.1 % of mid 100.05: bids 99.95.. (=0 levels above 99.95 except 100.0 -> 1 level...)
    mid = 100.05
    b = sum(1.0 for i in range(20) if round(100.0 - .1 * i, 1) >= mid * .999)
    a = sum(1.0 for i in range(20) if round(100.1 + .1 * i, 1) <= mid * 1.001)
    assert r["imb_01_avg"] is not None
    assert rows[1]["imb_01_close"] == pytest.approx((b - a) / (b + a))
    outcomes = {(w["side"], w["price"]): w["outcome"] for w in r["walls"]}
    assert outcomes == {("bid", 99.0): "pulled", ("ask", 101.5): "eaten"}
    assert len(r["top_levels"]["bids"]) == 20
    bids = r["depth_buckets"]["bids"]
    assert [x[0] for x in bids] == [100.0, 99.0, 98.0]
    assert bids[0][1:] == [1.0, 1.0, 3.0, pytest.approx(5 / 3)]


# ------------------------------------------------------------------ PostgreSQL

LOOPS = {}


@pytest.fixture
def pg():
    dsn = os.environ.get("POSTGRES_DSN")
    if not dsn:
        pytest.skip("POSTGRES_DSN required")
    import asyncpg
    from grid.db import Database
    from grid.migrations import apply_migrations
    schema = "meb_" + uuid.uuid4().hex[:10]
    loop = asyncio.new_event_loop()

    async def setup():
        admin = await asyncpg.connect(dsn)
        await admin.execute(f'CREATE SCHEMA "{schema}"')
        await admin.close()

        async def search_path(conn):
            await conn.execute(f'SET search_path TO "{schema}"')
        pool = await asyncpg.create_pool(dsn, min_size=1, max_size=3, setup=search_path)
        db = Database()
        db.pool = pool
        await db.ensure_schema()
        await apply_migrations(pool)
        return pool

    pool = loop.run_until_complete(setup())
    LOOPS[id(pool)] = loop
    yield pool

    async def teardown():
        await pool.close()
        admin = await asyncpg.connect(dsn)
        await admin.execute(f'DROP SCHEMA "{schema}" CASCADE')
        await admin.close()
    loop.run_until_complete(teardown())
    loop.close()


def run(pool, coro):
    return LOOPS[id(pool)].run_until_complete(coro)


async def insert(pool, rows, symbol="BTCUSDT", ingest=None):
    await pool.executemany("""INSERT INTO market_events(symbol,event_ts,event_type,payload,ingest_ts)
      VALUES($1,to_timestamp($2::bigint/1000.0),$3,$4::jsonb,COALESCE($5,now())) ON CONFLICT DO NOTHING""",
                           [(symbol, t, k, json.dumps(p), ingest) for t, k, p in rows])


async def stored(pool, symbol, start, end):
    return [{"ts_us": e["ts_us"], "event_type": e["event_type"], "source": e["source"], "payload": e["payload"]}
            for e in await meb._live_events(pool, symbol, start, end)]


async def read_back(pool, symbol, start, end):
    return [{"ts_us": meb.to_us(e["ts"]), "event_type": e["event_type"], "source": e["source"],
             "payload": e["payload"]} async for e in meb.iter_market_events(pool, symbol, start, end)]


OLD = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(days=10)
OLD_MS = meb.to_us(meb.window_start(OLD, 300)) // 1000


def test_migration_78_applies_to_the_current_schema(pg):
    async def check():
        names = {r["relname"] for r in await pg.fetch(
            "SELECT relname FROM pg_class WHERE relnamespace=current_schema()::regnamespace")}
        assert {"market_event_blocks", "market_event_block_days", "market_event_pack_state",
                "orderbook_minute_1m", "market_events_ingest_brin", "market_event_blocks_start_brin",
                "orderbook_minute_1m_ts_brin"} <= names
        storage = await pg.fetchval("""SELECT attstorage::text FROM pg_attribute
          WHERE attrelid='market_event_blocks'::regclass AND attname='payload'""")
        assert storage == "e"
        method = await pg.fetchval("""SELECT attcompression::text FROM pg_attribute
          WHERE attrelid='market_events'::regclass AND attname='payload'""")
        assert method == ""  # pglz stays: it stores less than lz4 here (measured)
        assert await pg.fetchval("SELECT name FROM schema_migrations WHERE version=78") == "market_event_blocks"
    run(pg, check())


def test_pack_then_read_gives_exactly_the_stored_events(pg):
    rows = synthetic(660, OLD_MS)  # 11 minutes: three 5-minute windows
    run(pg, insert(pg, rows))
    start, end = meb.from_us(OLD_MS * 1000), meb.from_us((OLD_MS + 900_000) * 1000)
    before = run(pg, stored(pg, "BTCUSDT", start, end))
    out = run(pg, meb.pack_once(pg, lag=timedelta(0)))
    assert out["packed"] == 3 and out["failed"] == 0
    assert canon(run(pg, read_back(pg, "BTCUSDT", start, end))) == canon(before)
    snaps = run(pg, pg.fetchval("SELECT sum(snapshots) FROM orderbook_minute_1m"))
    assert snaps == sum(1 for r in rows if r[1] == "orderbook_snapshot")
    # A sub-range in the middle of a block reads only that range.
    mid_s, mid_e = start + timedelta(seconds=100), start + timedelta(seconds=400)
    part = run(pg, read_back(pg, "BTCUSDT", mid_s, mid_e))
    assert canon(part) == canon([e for e in before if meb.to_us(mid_s) <= e["ts_us"] < meb.to_us(mid_e)])


def test_packing_does_not_hold_up_the_event_loop(pg):
    rows = synthetic(300, OLD_MS)
    run(pg, insert(pg, rows))
    began = time.perf_counter()
    meb.encode_block(OLD_MS * 1000, as_events(rows))
    work = time.perf_counter() - began                   # what the loop would wait for

    async def check():
        await meb._in_encoder(0, None, [], 10)           # the process has started
        lags, done = [], asyncio.Event()

        async def heartbeat():
            while not done.is_set():
                t = time.perf_counter()
                await asyncio.sleep(.005)
                lags.append(time.perf_counter() - t - .005)
        task = asyncio.create_task(heartbeat())
        out = await meb.pack_once(pg, lag=timedelta(0))
        done.set()
        await task
        assert out["packed"] == 1
        return max(lags)
    lag = run(pg, check())
    assert lag < work / 2, (lag, work)


def test_retention_deletes_live_rows_only_after_they_are_packed(pg):
    from grid.retention_v2 import cleanup_dataset_safe, register_consumer
    rows = synthetic(300, OLD_MS)
    run(pg, insert(pg, rows, ingest=OLD))
    run(pg, register_consumer(pg, "market_events", meb.CONSUMER, required=True, active=True))
    count = "SELECT count(*) FROM market_events"
    n = run(pg, pg.fetchval(count))
    assert run(pg, cleanup_dataset_safe(pg, "market_events", 7)) == 0  # not packed: kept
    assert run(pg, pg.fetchval(count)) == n
    run(pg, meb.pack_once(pg, lag=timedelta(0)))
    # A late row (WAL replay) for the packed window arrives after the pass.
    late = (OLD_MS + 1234, "trade_tape_250ms", {"late": True})
    run(pg, insert(pg, [late]))
    assert run(pg, cleanup_dataset_safe(pg, "market_events", 7)) == n
    assert run(pg, pg.fetchval(count)) == 1  # the late row stays until merged
    later = datetime.now(timezone.utc) + timedelta(minutes=11)
    out = run(pg, meb.pack_once(pg, now=later, lag=timedelta(0)))
    assert out["merged"] == 1 and out["late_windows"] == 1
    assert run(pg, cleanup_dataset_safe(pg, "market_events", 7)) == 1
    start, end = meb.from_us(OLD_MS * 1000), meb.from_us((OLD_MS + 300_000) * 1000)
    back = run(pg, read_back(pg, "BTCUSDT", start, end))
    assert canon(back) == canon(as_events(rows + [late]))


def test_interrupted_pass_loses_nothing_and_duplicates_nothing(pg, monkeypatch):
    rows = synthetic(900, OLD_MS)
    run(pg, insert(pg, rows))
    real = meb._write_aggregates
    calls = []

    async def failing(c, symbol, rows):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("simulated crash in the middle of a window")
        await real(c, symbol, rows)
    monkeypatch.setattr(meb, "_write_aggregates", failing)
    out = run(pg, meb.pack_once(pg, lag=timedelta(0)))
    assert out["packed"] == 1 and out["failed"] == 1
    assert run(pg, pg.fetchval("SELECT count(*) FROM market_event_blocks")) == 1
    wm = run(pg, meb._watermark(pg, "BTCUSDT"))
    assert wm == meb.from_us((OLD_MS + 300_000) * 1000) - meb.US
    monkeypatch.setattr(meb, "_write_aggregates", real)
    out = run(pg, meb.pack_once(pg, lag=timedelta(0)))
    assert out["packed"] == 2 and out["failed"] == 0
    # Packing the same windows again (watermark lost) adds nothing.
    run(pg, pg.execute("DELETE FROM consumer_watermarks"))
    out = run(pg, meb.pack_once(pg, lag=timedelta(0)))
    assert out["packed"] == 0 and out["current"] == 3
    totals = run(pg, pg.fetchrow("""SELECT count(*) AS blocks, sum(events) AS events,
      (SELECT sum(blocks) FROM market_event_block_days) AS ledger FROM market_event_blocks"""))
    assert totals["blocks"] == 3 and totals["ledger"] == 3
    assert totals["events"] == run(pg, pg.fetchval("SELECT count(*) FROM market_events"))
    start, end = meb.from_us(OLD_MS * 1000), meb.from_us((OLD_MS + 900_000) * 1000)
    assert canon(run(pg, read_back(pg, "BTCUSDT", start, end))) == canon(run(pg, stored(pg, "BTCUSDT", start, end)))


def test_disk_budget_prunes_the_oldest_days_first(pg):
    for days in (9, 8, 7):
        base = meb.to_us(meb.window_start(datetime.now(timezone.utc) - timedelta(days=days), 300)) // 1000
        run(pg, insert(pg, synthetic(60, base, seed=days)))
    run(pg, meb.pack_once(pg, lag=timedelta(0)))
    days = [r["day"] for r in run(pg, pg.fetch("SELECT day FROM market_event_block_days ORDER BY day"))]
    assert len(days) == 3
    per_day = run(pg, pg.fetchval("SELECT max(packed_bytes) FROM market_event_block_days"))
    # Budget for about two days: exactly the oldest goes.
    out = run(pg, meb.prune_blocks(pg, 2 * per_day + 1))
    assert out["days"] == days[:1]
    assert run(pg, pg.fetchval("SELECT min(block_start) FROM market_event_blocks")).date() == days[1]
    # Under budget but the disk is at HARD: one more oldest day per pass.
    out = run(pg, meb.prune_blocks(pg, 10 ** 12, disk_state=lambda: "HARD"))
    assert out["days"] == days[1:2]
    out = run(pg, meb.prune_blocks(pg, 10 ** 12, disk_state=lambda: "NORMAL"))
    assert out["days"] == []
    # The newest day is never pruned within min_keep_days.
    out = run(pg, meb.prune_blocks(pg, 0, min_keep_days=30))
    assert out["days"] == []


def test_without_the_packer_book_snapshots_still_wait_for_the_exchange_archive(pg):
    """KEEP_SQL extends BOOK_COVERAGE: the packer only adds a second way out."""
    from grid.control_state import set_consumer_watermarks
    from grid.retention_v2 import cleanup_dataset_safe, register_consumer
    rows = synthetic(60, OLD_MS)
    run(pg, insert(pg, rows, ingest=OLD))
    run(pg, register_consumer(pg, "market_events", "other", required=True, active=True))
    run(pg, set_consumer_watermarks(pg, [("market_events", "other", "BTCUSDT", datetime.now(timezone.utc), True)]))
    books = sum(1 for r in rows if r[1] == "orderbook_snapshot")
    run(pg, cleanup_dataset_safe(pg, "market_events", 7))
    left = run(pg, pg.fetch("SELECT event_type, count(*) AS n FROM market_events GROUP BY 1"))
    assert {r["event_type"]: r["n"] for r in left} == {"orderbook_snapshot": books}
    run(pg, meb.pack_once(pg, lag=timedelta(0)))
    run(pg, cleanup_dataset_safe(pg, "market_events", 7))
    assert run(pg, pg.fetchval("SELECT count(*) FROM market_events")) == 0
    start, end = meb.from_us(OLD_MS * 1000), meb.from_us((OLD_MS + 60_000) * 1000)
    assert len(run(pg, read_back(pg, "BTCUSDT", start, end))) == books


def test_a_processor_busy_for_days_slows_packing_down_but_never_stops_it(monkeypatch):
    from grid import background_guard
    clock, reasons = [1000.0], ["cpu"]

    async def background(pool):
        return not reasons, list(reasons)

    async def active(pool):
        return True
    monkeypatch.setattr(background_guard, "background_work_allowed", background)
    monkeypatch.setattr(meb, "market_work_allowed", active)
    monkeypatch.setattr(meb.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(meb, "_turn", {})

    def at(second):
        clock[0] = 1000.0 + second
        return asyncio.run(meb.pack_allowed(None))
    assert not at(0) and not at(30)
    assert at(200) and at(200 + meb.CPU_TURN - 1)  # a late question still gets its whole turn
    assert not at(200 + meb.CPU_TURN)  # then others go first again
    assert at(200 + meb.CPU_TURN + meb.CPU_PATIENCE)
    reasons[:] = ["cpu", "db"]
    assert not at(900) and not at(2000)  # a busy database, memory or an operator's stop is never overruled
    reasons[:] = ["cpu"]
    assert not at(2001)
    reasons[:] = []
    assert at(2002)
