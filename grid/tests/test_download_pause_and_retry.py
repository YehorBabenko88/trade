"""Downloads on real PCs: pause, provider refusals, lost progress, old archive order."""
import asyncio
import datetime
import gzip
from types import SimpleNamespace

import aiohttp
import pytest

from grid import archive_pipeline_service as pipeline
from grid import derivatives_backfill, market_backfill
from grid.archive_stream_parser import iter_minute_aggregates

T0 = 1586476800
HEAD = "timestamp,symbol,side,size,price,trdMatchID\n"
ROWS = [(0, "Buy", 1, 100), (0, "Sell", 1, 101), (30, "Buy", 2, 105), (59, "Sell", 1, 102), (61, "Buy", 3, 110)]


def archive(tmp_path, rows):
    path = tmp_path / "archive"
    path.write_bytes(gzip.compress((HEAD + "".join(
        f"{T0 + s},BTCUSDT,{side},{size},{price},id{s}-{price}\n" for s, side, size, price in rows)).encode()))
    return str(path)


def test_newest_first_archive_gives_the_same_minutes(tmp_path):
    forward = list(iter_minute_aggregates(archive(tmp_path, ROWS), "BTCUSDT", 1))
    backward = list(iter_minute_aggregates(archive(tmp_path, ROWS[::-1]), "BTCUSDT", 1))
    assert [(m["open"], m["close"], m["trade_count"]) for m in forward] == [(100, 102, 4), (110, 110, 1)]
    assert sorted(backward, key=lambda m: m["ts"]) == forward


def test_archive_that_changes_direction_is_refused(tmp_path):
    for rows in ([ROWS[0], ROWS[2], ROWS[3], ROWS[2]], [ROWS[4], ROWS[2], ROWS[3]]):
        with pytest.raises(ValueError, match="monotonically"):
            list(iter_minute_aggregates(archive(tmp_path, rows), "BTCUSDT", 1))


def test_zero_volume_trade_does_not_lose_the_day(tmp_path):
    clean = list(iter_minute_aggregates(archive(tmp_path, ROWS), "BTCUSDT", 1))
    assert list(iter_minute_aggregates(archive(tmp_path, [*ROWS[:2], (5, "Sell", "0.0", 90), *ROWS[2:]]),
                                       "BTCUSDT", 1)) == clean
    with pytest.raises(ValueError, match="price or volume"):
        list(iter_minute_aggregates(archive(tmp_path, [(0, "Buy", -1, 100)]), "BTCUSDT", 1))


class Gate:
    """ACTIVE for the first ``open_checks`` checks, then paused."""

    def __init__(self, open_checks):
        self.left = open_checks

    async def __call__(self, pool):
        self.left -= 1
        return self.left >= 0


class Pool:
    def __init__(self):
        self.calls = []

    async def execute(self, sql, *args):
        self.calls.append((" ".join(sql.split()), args))


def archive_worker(monkeypatch, process, *, open_checks):
    log = SimpleNamespace(claimed=0, failed=[], released=[], waits=[])

    async def claim(pool, max_attempts):
        log.claimed += 1
        return {"symbol": "BTCUSDT", "archive_date": datetime.date(2024, 1, 1)}

    async def fail(pool, job, error, max_attempts):
        log.failed.append(str(error))

    async def release(pool, job, error):
        log.released.append(str(error))

    async def recover(pool, max_attempts):
        return None

    async def wait(stop, seconds):
        log.waits.append(seconds)

    for name, value in (("claim_archive_job", claim), ("fail_archive_job", fail), ("process_archive", process),
                        ("release_archive_job", release), ("recover_stale_archive_jobs", recover),
                        ("wait_or_stop", wait), ("market_work_allowed", Gate(open_checks))):
        monkeypatch.setattr(pipeline, name, value)
    asyncio.run(asyncio.wait_for(pipeline.run_archive_worker(Pool(), "root", {"BTCUSDT": 1}), 5))
    return log


def test_pause_stops_the_archive_queue_between_files(monkeypatch):
    async def process(*args):
        return None
    assert archive_worker(monkeypatch, process, open_checks=2).claimed == 2


def test_archive_worker_waits_for_discovery_on_an_empty_queue(monkeypatch):
    async def run():
        discovery = asyncio.get_running_loop().create_future()
        job = {"symbol": "BTCUSDT"}
        processed = []
        claims = iter((None, job, None))

        async def claim(pool, max_attempts):
            entry = next(claims)
            if not discovery.done():
                discovery.set_result(None)
            return entry

        async def wait(stop, seconds):
            pass

        async def recover(pool, max_attempts):
            pass

        async def process(pool, entry, root, tick):
            processed.append(entry)

        monkeypatch.setattr(pipeline, "market_work_allowed", Gate(3))
        monkeypatch.setattr(pipeline, "recover_stale_archive_jobs", recover)
        monkeypatch.setattr(pipeline, "claim_archive_job", claim)
        monkeypatch.setattr(pipeline, "wait_or_stop", wait)
        monkeypatch.setattr(pipeline, "process_archive", process)
        result = await pipeline.run_archive_worker(
            Pool(), "root", {"BTCUSDT": 1}, discovery=discovery
        )
        assert result["processed"] == 1
        assert processed == [job]

    asyncio.run(run())


def test_archive_worker_rechecks_stale_claims_while_the_queue_is_busy(monkeypatch):
    async def run():
        now=0
        recovered=[]

        async def recover(pool, max_attempts):
            recovered.append(now)

        async def claim(pool, max_attempts):
            return {"symbol": "BTCUSDT"}

        async def process(pool, entry, root, tick):
            nonlocal now
            now+=30

        monkeypatch.setattr(asyncio.get_running_loop(), "time", lambda: now)
        monkeypatch.setattr(pipeline, "market_work_allowed", Gate(5))
        monkeypatch.setattr(pipeline, "recover_stale_archive_jobs", recover)
        monkeypatch.setattr(pipeline, "claim_archive_job", claim)
        monkeypatch.setattr(pipeline, "process_archive", process)
        result=await pipeline.run_archive_worker(Pool(), "root", {"BTCUSDT": 1})
        assert result["processed"]==5
        assert recovered==[0,60,120]

    asyncio.run(run())


def test_provider_refusal_waits_and_keeps_the_attempts(monkeypatch):
    async def process(*args):
        raise aiohttp.ClientResponseError(SimpleNamespace(real_url="u"), (), status=403, message="Forbidden")
    log = archive_worker(monkeypatch, process, open_checks=3)
    assert log.failed == [] and len(log.released) == 3
    assert log.waits == [5, 10, 20]


def test_bad_file_still_spends_an_attempt(monkeypatch):
    async def process(*args):
        raise ValueError("bad row")
    log = archive_worker(monkeypatch, process, open_checks=1)
    assert log.failed == ["bad row"] and log.released == []


def kline_pages(fail_at):
    calls = []

    async def fetch(base, symbol, interval, end_ms):
        calls.append(end_ms)
        if len(calls) == fail_at:
            raise RuntimeError("Bybit kline: svc error")
        top = 10_000 * 60_000 if end_ms is None else (end_ms + 1) - 60_000
        return [[str(top - i * 60_000), "1", "1", "1", "1", "1"] for i in range(1000)]
    return fetch, calls


async def store(pool, symbol, rows):
    times = [datetime.datetime.fromtimestamp(int(r[0]) / 1000, datetime.timezone.utc) for r in rows]
    return min(times), max(times)


def test_kline_progress_survives_a_failure_and_pause_stops_paging(monkeypatch):
    monkeypatch.setattr(market_backfill.time, "time", lambda: 10_000 * 60 + 15)
    monkeypatch.setattr(market_backfill, "store_kline_page", store)
    monkeypatch.setattr(market_backfill, "market_work_allowed", Gate(99))
    fetch, calls = kline_pages(fail_at=3)
    monkeypatch.setattr(market_backfill, "fetch_kline_page", fetch)
    pool = Pool()
    with pytest.raises(RuntimeError):
        asyncio.run(market_backfill.backfill_symbol(pool, "u", {"symbol": "BTCUSDT"}, pause=0))
    assert len(pool.calls) == 2 and pool.calls[-1][1][-1] == calls[2]  # the failed page is the saved cursor
    assert calls[0] == 10_000 * 60_000 - 1

    monkeypatch.setattr(market_backfill, "market_work_allowed", Gate(1))
    fetch, calls = kline_pages(fail_at=99)
    monkeypatch.setattr(market_backfill, "fetch_kline_page", fetch)
    result = asyncio.run(market_backfill.backfill_symbol(Pool(), "u", {"symbol": "BTCUSDT"}, pause=0))
    assert result["pages"] == 2 and not result["complete"]


@pytest.mark.parametrize("module,claim,work,worker", [
    (market_backfill, "claim_backfill", "backfill_symbol", "run_backfill_worker"),
    (derivatives_backfill, "claim", "backfill", "run_worker")])
def test_failed_backfills_wait_longer_each_time_and_obey_pause(monkeypatch, module, claim, work, worker):
    waits = []

    async def claimed(pool):
        return {"symbol": "BTCUSDT", "timeframe": "1"}

    async def refuse(*args, **kwargs):
        raise RuntimeError("Too many visits")

    async def wait(stop, seconds):
        waits.append(seconds)

    monkeypatch.setattr(module, claim, claimed)
    monkeypatch.setattr(module, work, refuse)
    monkeypatch.setattr(module, "wait_or_stop", wait)
    monkeypatch.setattr(module, "market_work_allowed", Gate(3))
    asyncio.run(asyncio.wait_for(getattr(module, worker)(Pool(), "u"), 5))
    assert waits == [5, 10, 20]


def test_history_is_retried_while_archives_are_still_downloading(monkeypatch):
    """An abandoned or failed history job must not wait hours for the archive queue."""
    from grid import archive_service
    rounds = []

    async def scenario():
        stop, archives = asyncio.Event(), asyncio.Event()

        async def history(*args, **kwargs):
            rounds.append("history")
            if len(rounds) == 3:
                archives.set()

        async def wait(event, seconds):
            await asyncio.sleep(0)

        async def nothing(*args, **kwargs):
            return None

        monkeypatch.setattr(archive_service, "run_backfill_worker", history)
        monkeypatch.setattr(archive_service.derivatives_backfill, "run_worker", nothing)
        monkeypatch.setattr(archive_service, "recover_stale_backfills", nothing)
        monkeypatch.setattr(archive_service, "reopen_forward_gaps", nothing)
        monkeypatch.setattr(archive_service, "wait_or_stop", wait)
        await asyncio.wait_for(archive_service.run_history(object(), asyncio.ensure_future(archives.wait()), stop), 5)

    asyncio.run(scenario())
    assert len(rounds) >= 3


def test_ohlcv_history_and_stale_recovery_do_not_wait_for_a_long_derivatives_walk(monkeypatch):
    """A claim left 'running' by a stopped process is recovered while derivatives still run."""
    from grid import archive_service
    events = []

    async def scenario():
        stop, archives = asyncio.Event(), asyncio.Event()
        derivatives_release = asyncio.Event()

        async def derivatives(*args, **kwargs):
            events.append("derivatives-start")
            await derivatives_release.wait()

        async def ohlcv(*args, **kwargs):
            events.append("ohlcv")
            if events.count("ohlcv") == 3:
                archives.set()
                derivatives_release.set()

        async def recover(pool):
            events.append("recover")

        async def reopen(pool):
            events.append("reopen")

        async def wait(event, seconds):
            await asyncio.sleep(0)

        monkeypatch.setattr(archive_service, "run_backfill_worker", ohlcv)
        monkeypatch.setattr(archive_service.derivatives_backfill, "run_worker", derivatives)
        monkeypatch.setattr(archive_service, "recover_stale_backfills", recover)
        monkeypatch.setattr(archive_service, "reopen_forward_gaps", reopen)
        monkeypatch.setattr(archive_service, "wait_or_stop", wait)
        await asyncio.wait_for(archive_service.run_history(object(), asyncio.ensure_future(archives.wait()), stop), 5)

    asyncio.run(scenario())
    # Three OHLCV rounds, each after a stale-claim recovery and a forward reopen,
    # all while the single derivatives walk was still blocked.
    first_release = events.index("ohlcv", events.index("ohlcv", events.index("ohlcv") + 1) + 1)
    assert events.count("derivatives-start") == 1
    assert events[:first_release + 1].count("recover") >= 3
    assert events[:first_release + 1].count("reopen") == 3


def forward_pages(newest_ms, top_ms):
    calls = []

    async def fetch(base, symbol, interval, end_ms):
        calls.append(end_ms)
        hi = (end_ms + 1) - 60_000
        rows = [[str(hi - i * 60_000), "1", "1", "1", "1", "1"] for i in range(1000) if hi - i * 60_000 > newest_ms - 60_000 * 5]
        return rows
    return fetch, calls


def test_finished_history_fills_the_forward_gap_before_moving_newest(monkeypatch):
    utc = datetime.timezone.utc
    newest = datetime.datetime.fromtimestamp(7_000 * 60, utc)
    monkeypatch.setattr(market_backfill.time, "time", lambda: 10_000 * 60 + 15)
    monkeypatch.setattr(market_backfill, "store_kline_page", store)
    monkeypatch.setattr(market_backfill, "market_work_allowed", Gate(99))
    fetch, calls = forward_pages(7_000 * 60_000, 10_000 * 60_000)
    monkeypatch.setattr(market_backfill, "fetch_kline_page", fetch)
    pool = Pool()
    state = {"symbol": "BTCUSDT", "timeframe": "1", "newest_loaded_ts": newest, "next_end_ms": 1}
    result = asyncio.run(market_backfill.backfill_symbol(pool, "u", state, pause=0))
    # The walk starts at the last closed minute and goes down to the stored newest minute.
    assert calls[0] == 10_000 * 60_000 - 1
    assert result["newest"] == datetime.datetime.fromtimestamp(9_999 * 60, utc)
    assert result["complete"]


def test_paused_forward_gap_keeps_newest_and_requeues(monkeypatch):
    utc = datetime.timezone.utc
    newest = datetime.datetime.fromtimestamp(1_000 * 60, utc)
    monkeypatch.setattr(market_backfill.time, "time", lambda: 10_000 * 60 + 15)
    monkeypatch.setattr(market_backfill, "store_kline_page", store)
    monkeypatch.setattr(market_backfill, "market_work_allowed", Gate(1))
    fetch, calls = forward_pages(1_000 * 60_000, 10_000 * 60_000)
    monkeypatch.setattr(market_backfill, "fetch_kline_page", fetch)
    pool = Pool()
    state = {"symbol": "BTCUSDT", "timeframe": "1", "newest_loaded_ts": newest, "next_end_ms": 1}
    result = asyncio.run(market_backfill.backfill_symbol(pool, "u", state, pause=0))
    assert result == {"symbol": "BTCUSDT", "oldest": None, "newest": None, "complete": False, "pages": 0}
    assert len(calls) == 2
    sql, args = pool.calls[-1]
    assert "status='queued'" in sql and "newest_loaded_ts" not in sql and args == ("BTCUSDT", "1")


def test_reopen_only_touches_finished_minute_histories_that_lag():
    pool = Pool()
    asyncio.run(market_backfill.reopen_forward_gaps(pool, lag_minutes=15))
    sql, args = pool.calls[0]
    assert "status='queued'" in sql and "WHERE status='done'" in sql
    assert "timeframe ~ '^[0-9]+$'" in sql and "newest_loaded_ts<now()-" in sql and args == (15,)
