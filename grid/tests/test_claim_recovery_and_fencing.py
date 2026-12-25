"""Claims of stopped processes are recovered, and a recovered claim's old owner
cannot overwrite the work of the newer claim (archive discovery, REST backfill)."""
import asyncio
from datetime import date, datetime, timedelta, timezone

import pytest

from grid import archive_discovery_service as discovery
from grid import derivatives_backfill, market_backfill
from grid.download_retry import recover_stale_backfills
from tests.test_history_analysis import env  # noqa: F401  (disposable schema)

SYMBOL = "BTCUSDT"


# ------------------------------------------------------------------ archive discovery

def test_discovery_claim_of_a_stopped_process_is_recovered(env):
    """A scan cancelled or killed after its claim left the symbol 'running' forever:
    nothing re-queued it, so its archive was never discovered again and
    history_analysis waited on 'archive_discovery_running' for good."""
    loop, pool = env

    async def go():
        await discovery.seed_discovery(pool, [SYMBOL])
        first = await discovery.claim_discovery(pool)
        assert first["symbol"] == SYMBOL
        # The process stops here (no status write). A fresh claim is refused...
        assert await discovery.claim_discovery(pool) is None
        # ...until the claim is older than a scan can take.
        await pool.execute("UPDATE trade_archive_discovery SET last_scan_at=now()-interval '31 minutes'")
        second = await discovery.claim_discovery(pool)
        assert second is not None and second["symbol"] == SYMBOL
        assert second["claimed_at"] != first["claimed_at"]
    loop.run_until_complete(go())


def test_recovered_discovery_claim_cannot_overwrite_the_newer_scan(env, monkeypatch):
    loop, pool = env
    gate, release = asyncio.Event(), asyncio.Event()

    async def slow_listing(base_url, symbol):
        gate.set()
        await release.wait()
        # An older listing than the newer scan saw.
        return {"dates": [date(2023, 12, 30), date(2023, 12, 31)], "mode": "LISTING", "status": "READY"}

    async def listing(base_url, symbol):
        return {"dates": [date(2024, 1, 1)], "mode": "LISTING", "status": "READY"}

    async def go():
        await discovery.seed_discovery(pool, [SYMBOL])
        old = await discovery.claim_discovery(pool)
        monkeypatch.setattr(discovery, "list_symbol_archives", slow_listing)
        old_scan = asyncio.ensure_future(discovery.scan_symbol(pool, "x", SYMBOL, claimed_at=old["claimed_at"]))
        await gate.wait()
        # The old scan stalls past the stale window; another PC takes the symbol over.
        await pool.execute("UPDATE trade_archive_discovery SET last_scan_at=now()-interval '31 minutes'")
        new = await discovery.claim_discovery(pool)
        monkeypatch.setattr(discovery, "list_symbol_archives", listing)
        await discovery.scan_symbol(pool, "x", SYMBOL, claimed_at=new["claimed_at"])
        release.set()
        with pytest.raises(discovery.DiscoveryClaimLost):
            await old_scan
        row = await pool.fetchrow("SELECT status,discovered_files FROM trade_archive_discovery WHERE symbol=$1",
                                  SYMBOL)
        queued = await pool.fetchval("SELECT count(*) FROM trade_archive_backfill WHERE symbol=$1", SYMBOL)
        return dict(row), queued

    # The stale scan's status and its queue rows are rolled back together.
    assert loop.run_until_complete(go()) == ({"status": "done", "discovered_files": 1}, 1)


# ------------------------------------------------------------------ REST backfill

async def _instrument(pool):
    from grid.instrument_lifecycle import ensure_instrument_schema
    await ensure_instrument_schema(pool)
    await pool.execute("""INSERT INTO instruments(symbol,status,metadata) VALUES($1,'Trading','{}'::jsonb)
      ON CONFLICT(symbol) DO NOTHING""", SYMBOL)


def _kline_pages(top_ms):
    async def fetch(base_url, symbol, interval="1", end_ms=None, limit=1000):
        hi = top_ms if end_ms is None else (end_ms + 1) - 60_000
        return [[str(hi - i * 60_000), "1", "1", "1", "1", "1", "1"] for i in range(1000)]
    return fetch


def test_recovered_kline_backfill_claim_cannot_move_the_newer_claims_cursor(env, monkeypatch):
    """Without a fence the stopped walker's late page and final status overwrote the
    newer claim's cursor (next_end_ms) and status, and its error path set 'retry'
    on a job another PC was running, so a third PC could claim it as well."""
    loop, pool = env
    monkeypatch.setattr(market_backfill.time, "time", lambda: 1_000_000 * 60 + 15)
    monkeypatch.setattr(market_backfill, "fetch_kline_page", _kline_pages(999_999 * 60_000))

    async def go():
        await _instrument(pool)
        await market_backfill.seed_backfill(pool, [SYMBOL])
        old = await market_backfill.claim_backfill(pool)
        await recover_stale_backfills(pool, stale_minutes=-1)  # the old walker is presumed dead
        new = await market_backfill.claim_backfill(pool)
        await market_backfill.backfill_symbol(pool, "x", new, max_pages=3, pause=0)
        after_new = dict(await pool.fetchrow("SELECT status,next_end_ms,attempts FROM market_backfill_state"))
        with pytest.raises(market_backfill.BackfillClaimLost):
            await market_backfill.backfill_symbol(pool, "x", old, max_pages=1, pause=0)
        return after_new, dict(await pool.fetchrow("SELECT status,next_end_ms,attempts FROM market_backfill_state"))

    after_new, final = loop.run_until_complete(go())
    assert final == after_new


def test_kline_worker_does_not_requeue_a_job_it_lost(env, monkeypatch):
    loop, pool = env

    async def go():
        await _instrument(pool)
        await market_backfill.seed_backfill(pool, [SYMBOL])

        async def lose_claim_then_fail(pool_, base_url, state, max_pages=50, pause=.08):
            await recover_stale_backfills(pool, stale_minutes=-1)
            await market_backfill.claim_backfill(pool)  # another PC runs it now
            raise RuntimeError("Bybit kline: svc error")

        async def no_wait(stop, seconds):
            return None
        monkeypatch.setattr(market_backfill, "backfill_symbol", lose_claim_then_fail)
        monkeypatch.setattr(market_backfill, "wait_or_stop", no_wait)
        stop = asyncio.Event()

        async def stop_after_one(*args):
            stop.set()
            return True
        monkeypatch.setattr(market_backfill, "market_work_allowed", stop_after_one)
        await market_backfill.run_backfill_worker(pool, "x", stop)
        return dict(await pool.fetchrow("SELECT status,attempts,last_error FROM market_backfill_state"))

    assert loop.run_until_complete(go()) == {"status": "running", "attempts": 2, "last_error": None}


def test_forward_fill_keeps_its_claim_alive(env, monkeypatch):
    """The forward fill walks up to 500 pages without a checkpoint; each page must
    refresh the claim so the 10-minute stale recovery does not hand it to another PC."""
    loop, pool = env
    monkeypatch.setattr(market_backfill.time, "time", lambda: 1_000_000 * 60 + 15)
    monkeypatch.setattr(market_backfill, "fetch_kline_page", _kline_pages(999_999 * 60_000))

    async def go():
        await _instrument(pool)
        await market_backfill.seed_backfill(pool, [SYMBOL])
        state = await market_backfill.claim_backfill(pool)
        await pool.execute("UPDATE market_backfill_state SET updated_at=now()-interval '1 hour'")
        newest = datetime.fromtimestamp((999_999 - 2500) * 60, timezone.utc)
        await market_backfill.fill_forward_gap(pool, "x", SYMBOL, "1", newest, pause=0, state=state)
        return await pool.fetchval("SELECT now()-updated_at FROM market_backfill_state")

    assert loop.run_until_complete(go()) < timedelta(minutes=1)


def test_recovered_derivatives_claim_cannot_overwrite_the_newer_claim(env):
    loop, pool = env

    async def fetch(base_url, dataset, symbol, end_ms):
        hi = 10_000_000 * 60_000 if end_ms is None else end_ms + 1 - 60_000
        return [[str(hi - i * 60_000), "1", "1", "1", "1"] for i in range(1000)]

    async def go():
        await _instrument(pool)
        await derivatives_backfill.seed(pool, [SYMBOL], datasets=("mark_price",))
        old = await derivatives_backfill.claim(pool)
        await recover_stale_backfills(pool, stale_minutes=-1)
        new = await derivatives_backfill.claim(pool)
        await derivatives_backfill.backfill(pool, "x", new, max_pages=2, pause=0, fetch=fetch)
        before = dict(await pool.fetchrow("SELECT status,next_end_ms FROM market_backfill_state"))
        with pytest.raises(market_backfill.BackfillClaimLost):
            await derivatives_backfill.backfill(pool, "x", old, max_pages=1, pause=0, fetch=fetch)
        return before, dict(await pool.fetchrow("SELECT status,next_end_ms FROM market_backfill_state"))

    before, after = loop.run_until_complete(go())
    assert after == before
