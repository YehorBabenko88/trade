import asyncio
import contextlib
import csv
import gzip
import os
from datetime import date, datetime, timedelta, timezone

from grid import book_tape_archive as scalp, orderbook_archive as book
from grid.strategy_journal import DENSITY, SCALP
from tests.test_history_analysis import env  # noqa: F401


def test_scalp_waits_for_verified_tape_and_replays_immutable_files(env, tmp_path):
    loop, pool = env
    symbol, day = "BTCUSDT", date(2023, 5, 1)
    start = datetime.combine(day, datetime.min.time(), timezone.utc)
    file = book.store.archive_path(tmp_path, symbol, day)
    file.parent.mkdir(parents=True)
    file.write_bytes(b"synthetic book")
    receipt = book.store.inspect(file)
    tape = tmp_path / "source.gz"
    tape.write_bytes(gzip.compress(b"synthetic trades"))
    expected = book.store.inspect(tape)["sha256"]

    async def download(url, work, **kwargs):
        assert kwargs["expected_sha256"] == expected
        path = work / "download"
        path.write_bytes(tape.read_bytes())
        return book.store.inspect(path)

    async def math(command, work):
        assert command == "journal-scalp-day"
        assert os.path.samefile(file, work / "book.zip")
        assert (work / "tape.gz").read_bytes() == tape.read_bytes()
        with (work / "levels.csv").open(newline="") as stream:
            assert list(csv.reader(stream))
        (work / "trades.csv").write_text("")
        t = int(start.timestamp() * 1000)
        return dict(strategy_id=SCALP[0],strategy_version=SCALP[1],symbol=symbol,day_ms=t,
                    messages=100,gaps=0,densities=0,reached=0,pulled=0,trades=0,first_ms=t,last_ms=t+1000)

    async def go():
        await pool.execute("""INSERT INTO orderbook_archive_files(symbol,day,bytes,sha256) VALUES($1,$2,$3,$4)""",
                           symbol,day,receipt["bytes"],receipt["sha256"])
        await pool.execute("""INSERT INTO orderbook_archive_days(strategy_id,strategy_version,symbol,day,priority,status)
          VALUES($1,$2,$3,$4,0,'done')""",*DENSITY,symbol,day)
        await scalp.seed(pool)
        assert await pool.fetchrow(book.CLAIM_SQL,*SCALP) is None
        await pool.execute("""INSERT INTO trade_archive_backfill(symbol,archive_date,status,source_uri)
          VALUES($1,$2,'done','https://example.invalid/tape')""",symbol,day)
        await pool.execute("""INSERT INTO archive_compaction_manifests(symbol,archive_date,source_sha256,source_rows,
          derived_candles,derived_footprint_rows,status) VALUES($1,$2,$3,1,1,1,'COMPACTED')""",symbol,day,expected)
        await pool.executemany("""INSERT INTO ohlcv_1m(symbol,ts,open,high,low,close,volume)
          VALUES($1,$2,100,103,97,100,1)""",[(symbol,start-timedelta(minutes=i)) for i in range(1,61)])
        await scalp.seed(pool)
        job = await pool.fetchrow(book.CLAIM_SQL,*SCALP)
        await scalp.process(pool,job,tmp_path,math=math,fetch=download)
        assert (tmp_path/"trade-history"/symbol/f"{day.isoformat()}.gz").is_file()
        assert await pool.fetchval("SELECT status FROM orderbook_archive_days WHERE strategy_id=$1",SCALP[0])=="done"
        assert not list(tmp_path.glob("orderbook-day-*"))

    loop.run_until_complete(go())


def test_a_pc_claims_only_days_it_has_and_waits_longer_each_time(env, tmp_path, monkeypatch):
    loop, pool = env
    here, elsewhere = date(2023, 5, 2), date(2023, 5, 1)
    asked = []

    async def allowed(pool):
        return True, []

    async def missing(pool, job, root):
        asked.append(job["day"])
        raise book.LocalArchiveMissing("no manifest")
    monkeypatch.setattr(book, "background_work_allowed", allowed)
    monkeypatch.setattr(book, "archive_allowed", lambda *a: (True, {}))
    monkeypatch.setattr(scalp, "process", missing)
    monkeypatch.setattr(scalp.settings, "orderbook_scalp_enabled", True)
    file = book.store.archive_path(tmp_path, "BTCUSDT", here)
    file.parent.mkdir(parents=True)
    file.write_bytes(b"synthetic book")
    (file.parent / "notes.zip").write_bytes(b"")

    async def go():
        await pool.executemany("""INSERT INTO orderbook_archive_days(strategy_id,strategy_version,symbol,day,priority)
          VALUES($1,$2,'BTCUSDT',$3,0)""", [(*SCALP, d) for d in (elsewhere, here)])
        pauses = []
        for _ in range(7):
            stop = asyncio.Event()

            async def idle(event, seconds):
                event.set()
            monkeypatch.setattr(scalp, "wait_or_stop", idle)
            await scalp.run(pool, tmp_path, stop)
            row = await pool.fetchrow("""SELECT status,attempts,extract(epoch FROM retry_at-updated_at)::int AS pause
              FROM orderbook_archive_days WHERE day=$1""", here)
            assert (row["status"], row["attempts"]) == ("pending", 0)
            pauses.append(row["pause"])
            await pool.execute("UPDATE orderbook_archive_days SET retry_at=now() WHERE day=$1", here)
        assert asked == [here] * 7               # the other PC's day stayed free for it
        assert pauses == [600, 1200, 2400, 4800, 9600, 19200, 21600]
        assert await pool.fetchval("SELECT retry_at FROM orderbook_archive_days WHERE day=$1", elsewhere) is None
    loop.run_until_complete(go())


def test_retention_does_not_read_the_kept_book_again(env):
    from grid.retention_v2 import cleanup_dataset_safe, register_consumer

    loop, pool = env
    symbol, first = "BTCUSDT", datetime(2023, 5, 1, tzinfo=timezone.utc)
    READ = """SELECT sum(pg_stat_get_xact_tuples_fetched(o)+pg_stat_get_xact_tuples_returned(o))::bigint
      FROM (SELECT 'market_events'::regclass::oid AS o UNION ALL
            SELECT indexrelid FROM pg_index WHERE indrelid='market_events'::regclass) x"""

    async def go():
        await register_consumer(pool, "market_events", "test")
        await pool.execute("""INSERT INTO consumer_watermarks(dataset,consumer,symbol,consumed_through)
          VALUES('market_events','test',$1,now())""", symbol)
        await pool.execute("""INSERT INTO market_events(symbol,event_ts,event_type,payload)
          SELECT $1,$2::timestamptz+i*interval '20 seconds','orderbook_snapshot',jsonb_build_object('i',i)
          FROM generate_series(0,19999) i""", symbol, first)
        await pool.execute("""INSERT INTO market_events(symbol,event_ts,event_type,payload)
          SELECT $1,$2::timestamptz+i*interval '1 hour','derivatives_ticker','{}' FROM generate_series(0,99) i""",
                           symbol, first)
        # the second of five days has an archive
        day = first + timedelta(days=1)
        await pool.execute("""INSERT INTO orderbook_archive_days(strategy_id,strategy_version,symbol,day,priority,
          status,bytes,sha256,gaps,first_ts,last_ts) VALUES($1,$2,$3,$4,0,'done',123,'abc',0,$5,$6)""",
                           *DENSITY, symbol, day.date(), day, day + timedelta(days=1, milliseconds=-1))
        await pool.execute("INSERT INTO orderbook_archive_files(symbol,day,bytes,sha256) VALUES($1,$2,123,'abc')",
                           symbol, day.date())
        await pool.execute("ANALYZE market_events")
        assert await cleanup_dataset_safe(pool, "market_events", 7) == 100 + 4320
        assert await pool.fetchval("SELECT count(*) FROM market_events") == 20_000 - 4320
        await pool.execute("VACUUM ANALYZE market_events")

        class Counted:
            """The pool with one connection, so that its counters show what a pass read."""
            def __init__(self, con):
                self.con, self.fetch, self.fetchval = con, con.fetch, con.fetchval

            @contextlib.asynccontextmanager
            async def acquire(self):
                yield self.con
        async with pool.acquire() as con, con.transaction():
            before = await con.fetchval(READ)
            assert await cleanup_dataset_safe(Counted(con), "market_events", 7) == 0
            read = await con.fetchval(READ) - before
        assert read < 200, read
    loop.run_until_complete(go())


def test_retention_keeps_live_book_until_compressed_archive_covers_timestamp(env):
    from grid.retention_v2 import cleanup_dataset_safe, register_consumer

    loop, pool = env
    symbol, day = "BTCUSDT", date(2023, 5, 1)
    stamp = datetime.combine(day, datetime.min.time(), timezone.utc)

    async def go():
        await register_consumer(pool, "market_events", "test")
        await pool.execute("""INSERT INTO consumer_watermarks(dataset,consumer,symbol,consumed_through)
          VALUES('market_events','test',$1,$2)""", symbol, stamp)
        await pool.executemany("""INSERT INTO market_events(symbol,event_ts,event_type,payload)
          VALUES($1,$2,$3,'{}')""",
                               [(symbol,stamp,"orderbook_snapshot"),(symbol,stamp,"derivatives_ticker")])
        assert await cleanup_dataset_safe(pool,"market_events",7)==1
        await pool.execute("""INSERT INTO orderbook_archive_days(strategy_id,strategy_version,symbol,day,priority,
          status,bytes,sha256,gaps,first_ts,last_ts) VALUES($1,$2,$3,$4,0,'done',123,'abc',0,$5,$6)""",
                           *DENSITY,symbol,day,stamp,stamp+timedelta(days=1))
        assert await cleanup_dataset_safe(pool,"market_events",7)==0
        await pool.execute("""INSERT INTO orderbook_archive_files(symbol,day,bytes,sha256) VALUES($1,$2,123,'abc')""",
                           symbol,day)
        assert await cleanup_dataset_safe(pool,"market_events",7)==1

    loop.run_until_complete(go())
