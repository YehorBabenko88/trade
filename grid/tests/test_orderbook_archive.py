"""Order book archive, durable compressed storage and journal integration."""
import asyncio
import csv
import json
import os
import zipfile
from datetime import date, datetime, timedelta, timezone

import aiohttp
import pytest

from grid import orderbook_archive as oa
from grid.archive_download import ArchiveUnavailable
from grid.strategy_journal import DENSITY, DENSITY_REPORT_DAYS, STAGE, StrategyJournal, build_router
from tests.test_history_analysis import env  # noqa: F401  (disposable schema)

SYMBOL = "BTCUSDT"
DAY = oa.FIRST_DAY + timedelta(days=28)
RESULT = {"messages": 9, "gaps": 0, "densities": 4, "reached": 2, "pulled": 1, "trades": 1}


def ms(day):
    return int(datetime(day.year, day.month, day.day, tzinfo=timezone.utc).timestamp() * 1000)


def test_early_days_cover_the_whole_range():
    days = [oa.FIRST_DAY + timedelta(days=i) for i in range(1400)]
    order = sorted(days, key=lambda d: (oa.priority(d), d))
    assert {d.year for d in order[:50]} == {2023, 2024, 2025, 2026}
    assert max((b - a).days for a, b in zip(sorted(order[:200]), sorted(order[:200])[1:])) <= 14


def test_file_names_follow_the_recorded_depth():
    assert [u.rsplit("/", 1)[1] for u in oa.urls(SYMBOL, date(2025, 8, 20), "https://x")] == [
        "2025-08-20_BTCUSDT_ob500.data.zip", "2025-08-20_BTCUSDT_ob200.data.zip"]
    assert oa.urls(SYMBOL, date(2025, 8, 21), "https://x/")[0] == "https://x/BTCUSDT/2025-08-21_BTCUSDT_ob200.data.zip"


def test_download_tries_the_other_depth(monkeypatch, tmp_path):
    seen = []

    async def verified(url, directory, *, max_bytes):
        assert max_bytes == oa.MAX_BOOK_BYTES
        seen.append(url)
        if len(seen) == 1:
            raise ArchiveUnavailable(url)
        return {"path": "p"}
    monkeypatch.setattr(oa, "download_verified", verified)
    assert asyncio.run(oa.download(SYMBOL, DAY, tmp_path)) == {"path": "p"} and len(seen) == 2


def test_sweep_removes_only_old_day_directories(tmp_path):
    old, new, other = tmp_path / "orderbook-day-a", tmp_path / "orderbook-day-b", tmp_path / "other"
    for p in (old, new, other):
        p.mkdir()
        (p / "f").write_text("x")
    for p in (old, other):
        os.utime(p, (1, 1))
    assert oa.sweep(tmp_path) == 1 and not old.exists() and new.exists() and other.exists()


async def fetch(symbol, day, directory):
    path = directory / "grid-archive-x"
    path.write_bytes(b"zip")
    return oa.store.inspect(path)


def fake_math(day_of=lambda work: json.loads((work / "day.json").read_text())["day_ms"]):
    async def math(command, work):
        assert command == "journal-density-day" and (work / "book.zip").read_bytes() == b"zip"
        t = day_of(work)
        row = dict(zip(STAGE, ("HOLD_TP05", t // 86_400_000 * 1_000_000 + 1, "1-3M", "BID", 100.0, t, "LONG", t + 1000,
                               100.1, 100.0, 100.2, 99.9, t + 2000, 100.2, "TP", .1, .04, .06, "", "")))
        with open(work / "trades.csv", "w", newline="") as f:
            csv.writer(f).writerow([row[c] for c in STAGE])
        return {**RESULT, "strategy_id": DENSITY[0], "strategy_version": DENSITY[1], "symbol": SYMBOL, "day_ms": t,
                "first_ms": t, "last_ms": t + 5000}
    return math


async def claim(pool):
    return await pool.fetchrow(oa.CLAIM_SQL, *DENSITY)


async def states(pool):
    return {r["day"]: (r["status"], r["attempts"]) for r in await pool.fetch(
        "SELECT day,status,attempts FROM orderbook_archive_days")}


def test_queue_stores_a_day_once_and_recovers(env, tmp_path):
    loop, pool = env

    async def go():
        today = oa.FIRST_DAY + timedelta(days=30)
        await oa.seed(pool, [SYMBOL], today)
        await oa.seed(pool, [SYMBOL], today)
        assert len(await states(pool)) == 30
        job = await claim(pool)
        assert job["day"] == oa.FIRST_DAY
        await oa.process(pool, job, tmp_path, fake_math(), fetch)
        row = await pool.fetchrow("SELECT * FROM orderbook_archive_days WHERE day=$1", job["day"])
        saved = oa.store.archive_path(tmp_path, SYMBOL, job["day"])
        assert (row["status"], row["densities"], row["trades"], row["sha256"]) == (
            "done", 4, 1, oa.store.inspect(saved)["sha256"])
        assert await pool.fetchval("SELECT count(*) FROM strategy_journal_trades") == 1
        assert not list(tmp_path.glob("orderbook-day-*"))
        await pool.execute("UPDATE orderbook_archive_days SET status='running' WHERE day=$1", job["day"])

        async def offline(*args):
            pytest.fail("the retained ZIP must be reused")

        await oa.process(pool, job, tmp_path, fake_math(), offline)
        assert await pool.fetchval("SELECT count(*) FROM strategy_journal_trades") == 1
        assert await pool.fetchval("SELECT count(*) FROM orderbook_archive_files") == 1

        # a day taken over by another process stores nothing
        job = await claim(pool)
        assert job["day"] == DAY
        await pool.execute("UPDATE orderbook_archive_days SET attempts=2,claim_generation=claim_generation+1 WHERE day=$1", DAY)
        with pytest.raises(RuntimeError):
            await oa.process(pool, job, tmp_path, fake_math(), fetch)
        assert await pool.fetchval("SELECT count(*) FROM strategy_journal_trades") == 1
        assert not list(tmp_path.glob("orderbook-day-*"))

        # an interrupted day is queued again, the third time it is given up
        for expected in (("pending", 2), ("failed", 3)):
            await pool.execute("UPDATE orderbook_archive_days SET updated_at=now()-interval '2 hours' WHERE day=$1", DAY)
            await oa.recover_stale(pool)
            assert (await states(pool))[DAY] == expected
            if expected[0] == "pending":
                assert (await claim(pool))["day"] == DAY
    loop.run_until_complete(go())


def test_lane_tells_missing_files_refusals_and_failures_apart(env, tmp_path, monkeypatch):
    loop, pool = env
    today = datetime.now(timezone.utc).date()
    days = [DAY, DAY + timedelta(days=1), DAY + timedelta(days=2), today - timedelta(days=1)]
    refused = []

    async def allowed(pool):
        return True, []

    async def no_wait(stop, seconds):
        refused.append(seconds)

    async def process(pool, job, root):
        if job["day"] in (days[0], days[3]):
            raise ArchiveUnavailable("404")
        if job["day"] == days[1]:
            raise RuntimeError("broken")
        if not refused:
            raise aiohttp.ClientConnectionError("down")
        return {**RESULT, **await oa.process(pool, job, root, fake_math(), fetch)}
    monkeypatch.setattr(oa, "background_work_allowed", allowed)
    monkeypatch.setattr(oa, "archive_allowed", lambda *a: (True, {}))
    monkeypatch.setattr(oa, "wait_or_stop", no_wait)

    async def go():
        await pool.executemany("""INSERT INTO orderbook_archive_days(strategy_id,strategy_version,symbol,day,priority)
          VALUES($1,$2,$3,$4,0)""", [(*DENSITY, SYMBOL, d) for d in days])
        assert await oa.run_lane(pool, tmp_path, asyncio.Event(), process) == 1
        assert await states(pool) == {days[0]: ("unavailable", 1), days[1]: ("pending", 1),
                                      days[2]: ("done", 1), days[3]: ("pending", 0)}
        assert refused == [5.0]                                        # the refusal did not use up an attempt
        assert await claim(pool) is None                               # both others wait for their retry time
    loop.run_until_complete(go())


def test_a_failed_day_leaves_no_file_and_a_finished_one_keeps_it(env, tmp_path, monkeypatch):
    loop, pool = env
    from asyncpg.transaction import Transaction
    commit = Transaction._Transaction__commit

    async def refused(self):
        await self._Transaction__rollback()
        raise RuntimeError("commit refused")

    async def go():
        await oa.seed(pool, [SYMBOL], oa.FIRST_DAY + timedelta(days=2))
        job = await claim(pool)
        saved = oa.store.archive_path(tmp_path, SYMBOL, job["day"])

        async def fail(*args):
            raise RuntimeError("disk full")
        with monkeypatch.context() as m:
            m.setattr(oa, "store_trades", fail)
            with pytest.raises(RuntimeError):
                await oa.process(pool, job, tmp_path, fake_math(), fetch)
        assert not saved.exists()
        # everything was written and only the commit itself failed
        link, calls = oa.store.publish, []

        def publish(*args):
            calls.append(link(*args))
            monkeypatch.setattr(Transaction, "_Transaction__commit", refused)
            return calls[-1]
        with monkeypatch.context() as m:
            m.setattr(oa.store, "publish", publish)
            restore = asyncio.create_task(asyncio.sleep(0))
            await restore
            with pytest.raises(RuntimeError, match="commit refused"):
                await oa.process(pool, job, tmp_path, fake_math(), fetch)
        monkeypatch.setattr(Transaction, "_Transaction__commit", commit)
        assert calls == [True] and not saved.exists()
        assert (await states(pool))[job["day"]][0] == "running"
        await oa.process(pool, job, tmp_path, fake_math(), fetch)
        assert saved.is_file() and (await states(pool))[job["day"]][0] == "done"
    loop.run_until_complete(go())


def test_a_long_day_keeps_its_claim(env, tmp_path, monkeypatch):
    loop, pool = env

    async def allowed(pool):
        return True, []

    async def slow(pool, job, root):
        await pool.execute("UPDATE orderbook_archive_days SET updated_at=now()-interval '2 hours'")
        for _ in range(100):                     # the renewal comes within a few rounds
            await asyncio.sleep(.02)
            if await pool.fetchval("SELECT updated_at>now()-interval '1 minute' FROM orderbook_archive_days"):
                break
        await oa.recover_stale(pool)
        return {**RESULT, **await oa.process(pool, job, root, fake_math(), fetch)}
    monkeypatch.setattr(oa, "background_work_allowed", allowed)
    monkeypatch.setattr(oa, "archive_allowed", lambda *a: (True, {}))
    monkeypatch.setattr(oa, "LEASE_SECONDS", .05, raising=False)

    async def go():
        await oa.seed(pool, [SYMBOL], oa.FIRST_DAY + timedelta(days=1))
        assert await oa.run_lane(pool, tmp_path, asyncio.Event(), slow) == 1
        assert await states(pool) == {oa.FIRST_DAY: ("done", 1)}
        assert len(asyncio.all_tasks()) == 1     # no renewal outlives its day
    loop.run_until_complete(go())


def test_summary_and_pattern_search(env, tmp_path):
    loop, pool = env
    reports = []

    async def math(command, work):
        reports.append(command)
        return {"tested": 0}

    async def go():
        summary = {r.path.rsplit("strategy-journal", 1)[1]: r.endpoint
                   for r in build_router(lambda: pool, lambda t: None).routes}[""]
        assert (await summary(SYMBOL, DENSITY[0], ""))["status"] == "NOT_STARTED"
        await oa.seed(pool, [SYMBOL], oa.FIRST_DAY + timedelta(days=DENSITY_REPORT_DAYS + 1))
        journal = StrategyJournal(pool, math=math)
        for _ in range(DENSITY_REPORT_DAYS):
            await oa.process(pool, await claim(pool), tmp_path, fake_math(), fetch)
        d = await summary(SYMBOL, DENSITY[0], "")
        assert d["status"] == "RUNNING" and (d["days"]["done"], d["days"]["total"]) == (28, 29)
        assert d["days"]["per_hour"] > 28                              # all done within seconds
        assert d["densities"] == {"densities": 112, "reached": 56, "pulled": 28}
        assert d["variants"][0]["trades"] == 28 and d["trading_authorized"] is False
        assert await journal.density_report(SYMBOL) and not await journal.density_report(SYMBOL)
        await pool.execute("UPDATE strategy_journal_reports SET created_at=now()-interval '7 hours'")
        assert await journal.density_report(SYMBOL)                    # days were added after that report
        assert reports == ["journal-patterns"] * 2
    loop.run_until_complete(go())


def test_real_math_replays_a_synthetic_day(env, tmp_path):
    pytest.importorskip("math_backtest.density_bounce")
    loop, pool = env
    t = ms(DAY)

    def line(kind, ts, bids, asks):
        return json.dumps({"type": kind, "ts": ts, "data": {"b": bids, "a": asks}})
    lines = [line("snapshot", t, [[str(100_000 - i), "20" if i == 10 else "0.1"] for i in range(60)],
                  [[str(100_001 + i), "0.1"] for i in range(60)])]
    lines += [line("delta", t + i * 1000, [], []) for i in range(1, 8)]
    lines += [line("delta", t + 7500, [[str(p), "0"] for p in range(99_991, 100_001)], [["99991", "1"]])]

    async def book(symbol, day, directory):
        path = directory / "grid-archive-x"
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr(f"{day}_{symbol}_ob500.data", "\n".join(lines))
        return oa.store.inspect(path)

    async def go():
        await oa.seed(pool, [SYMBOL], DAY + timedelta(days=1))
        await pool.execute("UPDATE orderbook_archive_days SET priority=-1 WHERE day=$1", DAY)
        r = await oa.process(pool, await claim(pool), tmp_path, fetch=book)
        assert (r["densities"], r["reached"]) == (1, 1)
        rows = await pool.fetch("SELECT DISTINCT exit_reason,strategy_id FROM strategy_journal_trades")
        assert [tuple(x) for x in rows] == [("DAY_END", DENSITY[0])]
    loop.run_until_complete(go())
