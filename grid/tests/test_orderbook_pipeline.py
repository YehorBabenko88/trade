"""Order book lanes: the next day downloads while the previous one replays."""
import asyncio
import functools
import time
from datetime import timedelta

from grid import orderbook_archive as oa
from grid.strategy_journal import DENSITY
from tests.test_history_analysis import env  # noqa: F401  (disposable schema)
from tests.test_orderbook_archive import SYMBOL, claim, fake_math, fetch, states

DOWNLOAD, REPLAY = .2, .3


def lane(pool, monkeypatch, log, guard=lambda calls: True):
    calls = []

    async def allowed(pool):
        calls.append(1)
        return guard(len(calls)), []

    async def slow_fetch(symbol, day, directory):
        log.append(("download", day, "start", time.monotonic()))
        await asyncio.sleep(DOWNLOAD)
        log.append(("download", day, "end", time.monotonic()))
        return await fetch(symbol, day, directory)

    def slow_math():
        quick = fake_math()

        async def math(command, work):
            day = oa.FIRST_DAY + timedelta(days=sum(1 for e in log if e[0] == "replay" and e[2] == "start"))
            log.append(("replay", day, "start", time.monotonic(), await pool.fetchval(
                "SELECT updated_at FROM orderbook_archive_days WHERE day=$1", day)))
            await asyncio.sleep(REPLAY)
            log.append(("replay", day, "end", time.monotonic(), await pool.fetchval("SELECT now()")))
            return await quick(command, work)
        return math
    monkeypatch.setattr(oa, "background_work_allowed", allowed)
    monkeypatch.setattr(oa, "archive_allowed", lambda *a: (True, {}))
    return functools.partial(oa.process, math=slow_math(), fetch=slow_fetch)


async def seeded(pool, days):
    await oa.seed(pool, [SYMBOL], oa.FIRST_DAY + timedelta(days=days))
    await pool.execute("UPDATE orderbook_archive_days SET priority=0")      # oldest day first


def test_next_day_downloads_while_the_previous_replays(env, tmp_path, monkeypatch):
    loop, pool = env
    log = []
    process = lane(pool, monkeypatch, log)

    async def go():
        await seeded(pool, 3)
        began = time.monotonic()
        assert await oa.run_lane(pool, tmp_path, asyncio.Event(), process, prefetch=True) == 3
        took = time.monotonic() - began
        assert {s for s, _ in (await states(pool)).values()} == {"done"}
        replays = sorted((e[3], e[1], e[2]) for e in log if e[0] == "replay")
        # one replay at a time
        assert [x[2] for x in replays] == ["start", "end"] * 3
        downloads = {(e[1], e[2]): e[3] for e in log if e[0] == "download"}
        starts = {e[1]: e[3] for e in log if e[0] == "replay" and e[2] == "start"}
        ends = {e[1]: e[3] for e in log if e[0] == "replay" and e[2] == "end"}
        first, second, third = sorted(starts)
        # the next download starts after the previous download, before the previous replay ends
        assert downloads[(first, "end")] <= downloads[(second, "start")] < ends[first]
        assert downloads[(second, "end")] <= downloads[(third, "start")] < ends[second]
        # never more than one day ahead: the third download waits for the first day to finish
        assert downloads[(third, "start")] >= ends[first]
        # a day that waited for its turn is touched, so it is not taken for an interrupted one
        touched = [e[4] for e in log if e[0] == "replay" and e[1] == second and e[2] == "start"][0]
        assert touched >= [e[4] for e in log if e[0] == "replay" and e[1] == first and e[2] == "end"][0]
        # sequential: 3 * (download + replay) = 1.5 s; pipelined: download + 3 replays = 1.1 s
        assert took < 3 * (DOWNLOAD + REPLAY)
    loop.run_until_complete(go())


def test_sequential_lane_is_unchanged(env, tmp_path, monkeypatch):
    loop, pool = env
    log = []
    process = lane(pool, monkeypatch, log)

    async def go():
        await seeded(pool, 2)
        assert await oa.run_lane(pool, tmp_path, asyncio.Event(), process) == 2
        order = [(e[0], e[2]) for e in sorted(log, key=lambda e: e[3])]
        assert order == [("download", "start"), ("download", "end"), ("replay", "start"), ("replay", "end")] * 2
    loop.run_until_complete(go())


def test_pressure_finishes_the_claimed_days_and_claims_no_more(env, tmp_path, monkeypatch):
    loop, pool = env
    log, stop = [], asyncio.Event()
    # the guard allows two claims, then reports pressure
    process = lane(pool, monkeypatch, log, guard=lambda calls: calls <= 2)
    waits = []

    async def wait(stop_event, seconds):
        waits.append(seconds)
        await asyncio.sleep(.05)
        if len(waits) >= 60:
            stop.set()
    monkeypatch.setattr(oa, "wait_or_stop", wait)

    async def go():
        await seeded(pool, 4)
        assert await oa.run_lane(pool, tmp_path, stop, process, prefetch=True) == 2
        assert sorted(s for s, _ in (await states(pool)).values()) == ["done", "done", "pending", "pending"]
        assert set(waits) == {15}
        assert await pool.fetchval("SELECT count(*) FROM orderbook_archive_days WHERE attempts>0") == 2
    loop.run_until_complete(go())


def test_a_lane_beyond_the_budget_claims_nothing(env, tmp_path, monkeypatch):
    loop, pool = env
    stop = asyncio.Event()
    process = lane(pool, monkeypatch, [])

    async def wait(stop_event, seconds):
        stop.set()
    monkeypatch.setattr(oa, "wait_or_stop", wait)

    async def refused():
        return False

    async def go():
        await seeded(pool, 2)
        assert await oa.run_lane(pool, tmp_path, stop, process, prefetch=True, admit=refused) == 0
        assert {s for s, _ in (await states(pool)).values()} == {"pending"}
        assert (await claim(pool))["day"] == oa.FIRST_DAY
    loop.run_until_complete(go())


def test_replay_turn_outside_a_pipelined_lane_does_nothing():
    async def go():
        async with oa.replay_turn(None, {"symbol": SYMBOL, "day": oa.FIRST_DAY, "claim_generation": 1}, DENSITY):
            return True
    assert asyncio.run(go())


def test_lanes_of_several_pcs_share_one_queue_without_doing_a_day_twice(env, tmp_path, monkeypatch):
    loop, pool = env
    log = []
    process = lane(pool, monkeypatch, log)

    async def go():
        await seeded(pool, 6)
        done = await asyncio.gather(*(oa.run_lane(pool, tmp_path / name, asyncio.Event(), process, prefetch=True)
                                      for name in ("pc1", "pc2")))
        assert sum(done) == 6 and min(done) >= 1
        assert {s for s, _ in (await states(pool)).values()} == {"done"}
        assert await pool.fetchval("SELECT count(*) FROM strategy_journal_trades") == 6
        assert sorted(e[1] for e in log if e[0] == "download" and e[2] == "start") == sorted(
            oa.FIRST_DAY + timedelta(days=i) for i in range(6))
    for name in ("pc1", "pc2"):
        (tmp_path / name).mkdir()
    loop.run_until_complete(go())
