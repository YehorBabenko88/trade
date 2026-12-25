"""Derivatives series follow the clock instead of ending at the first backfill run."""
import asyncio
import datetime

from grid import archive_service, derivatives_backfill

MINUTE = 60_000
UTC = datetime.timezone.utc


def dt(ms):
    return datetime.datetime.fromtimestamp(ms / 1000, UTC)


async def allowed(pool):
    return True


class Pool:
    def __init__(self, rows=()):
        self.rows = list(rows)
        self.calls = []

    async def fetch(self, sql, *args):
        return self.rows

    async def execute(self, sql, *args):
        self.calls.append((" ".join(sql.split()), args))


def test_a_failed_extension_does_not_stop_the_other_histories(monkeypatch):
    rounds = []

    async def scenario():
        stop, archives = asyncio.Event(), asyncio.Event()

        async def broken(*args, **kwargs):
            raise RuntimeError("exchange unavailable")

        async def ohlcv(*args, **kwargs):
            rounds.append("ohlcv")
            if len(rounds) == 3:
                archives.set()

        async def nothing(*args, **kwargs):
            return None

        async def wait(event, seconds):
            await asyncio.sleep(0)

        monkeypatch.setattr(derivatives_backfill, "extend_forward", broken)
        monkeypatch.setattr(derivatives_backfill, "run_worker", nothing)
        monkeypatch.setattr(archive_service, "run_backfill_worker", ohlcv)
        monkeypatch.setattr(archive_service, "reopen_forward_gaps", nothing)
        monkeypatch.setattr(archive_service, "recover_stale_backfills", nothing)
        monkeypatch.setattr(archive_service, "wait_or_stop", wait)
        await asyncio.wait_for(
            archive_service.run_history(object(), asyncio.ensure_future(archives.wait()), stop), 5)

    asyncio.run(scenario())
    assert len(rounds) >= 3


def derivatives_run(monkeypatch, fail_at=None):
    now, newest = 10_000 * MINUTE + 15_000, 8_500 * MINUTE
    stored, ends = [], []

    async def fetch(base, dataset, symbol, end_ms=None):
        ends.append(end_ms)
        if len(ends) == fail_at:
            raise RuntimeError("svc error")
        top = end_ms // MINUTE * MINUTE
        return [[str(top - i * MINUTE), "1", "1", "1", "2"] for i in range(1000)]

    async def store(pool, symbol, parsed):
        stored.extend(ts for ts, _ in parsed)

    monkeypatch.setattr(derivatives_backfill.time, "time", lambda: now / 1000)
    monkeypatch.setattr(derivatives_backfill, "store_rows", store)
    monkeypatch.setattr(derivatives_backfill, "market_work_allowed", allowed)
    pool = Pool([{"symbol": "BTCUSDT", "timeframe": "mark_price", "newest_loaded_ts": dt(newest)}])
    moved = asyncio.run(derivatives_backfill.extend_forward(pool, "u", pause=0, fetch=fetch))
    return newest, stored, ends, pool.calls, moved


def test_derivatives_extend_back_to_the_newest_row_then_move_the_edge(monkeypatch):
    newest, stored, ends, calls, moved = derivatives_run(monkeypatch)
    # The newest row is written again: it may have been a forming candle.
    assert sorted(stored) == list(range(newest, 10_000 * MINUTE, MINUTE))
    assert ends[0] == 10_000 * MINUTE - 1 and len(ends) == 2 and moved == 1
    assert [args[2] for _, args in calls] == [dt(9_999 * MINUTE)]


def test_derivatives_edge_stays_put_when_the_gap_was_not_closed(monkeypatch):
    *_, calls, moved = derivatives_run(monkeypatch, fail_at=2)
    assert calls == [] and moved == 0
