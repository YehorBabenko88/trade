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
