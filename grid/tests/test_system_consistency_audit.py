"""Cross-module consistency guards from docs/SYSTEM-CONSISTENCY-AUDIT.md.

- every PostgreSQL advisory-lock call site in the repository is registered
  here, and the single-key (bigint) lock constants never collide;
- the series-composition writer does no database work while the fleet is paused;
- the quiet-minute fill of a Math history document takes the previous close
  with the same precedence as the candles themselves (grid.minute_source).
"""
import asyncio
import os
import re
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
LOCK_CALL = re.compile(r"pg_(?:try_)?advisory(?:_xact)?_lock(?:_shared)?\s*\(")

# file -> single-key lock constants it uses: (name, None) for a module constant
# read from the source, (None, value) for a literal in the SQL text.
SINGLE_KEY_LOCKS = {
    "grid/grid/migrations.py": [(None, 0x42594347)],
    "grid/grid/history_analysis.py": [("LOCK_KEY", None)],
    "grid/grid/pattern_events.py": [("LOCK_KEY", None)],
    "grid/grid/strategy_journal.py": [("LOCK_KEY", None)],
    "grid/grid/series_research.py": [("LOCK", None)],
    "grid/grid/research_rules.py": [("LOCK", None), ("SUBMIT_LOCK", None)],
    "grid/grid/footprint_compaction.py": [("LOCK_KEY", None)],
    "grid/grid/market_event_blocks.py": [("LOCK_KEY", None)],
    "grid/grid/retention_v2.py": [("FOOTPRINT_DELETE_LOCK", None)],
    "grid/grid/telegram_idempotency.py": [("ADMISSION_LOCK_KEY", None)],
    "grid/grid/telegram_health_notifications.py": [("LOCK_KEY", None)],
    "grid/grid/ml_dispatcher.py": [("DISPATCH_LOCK_KEY", None)],
    "grid/grid/fleet_control.py": [(None, 734106029)],
    "grid/grid/update_protocol.py": [(None, 73531003)],
    "grid/market_data/capture_store.py": [("_WRITER_LOCK", None)],
    "grid/market_data/cli.py": [],  # the same _WRITER_LOCK, imported from capture_store
    "uni/unified_system/standby_failover.py": [(None, 792315608)],
}
# Archive materialization holds SLOT_LOCK_BASE + slot for slot < archive_materialize_slots.
SLOT_FILE, SLOT_NAME, MAX_SLOTS = "grid/grid/archive_worker.py", "SLOT_LOCK_BASE", 256
# Keys derived from data, not constants: hashtext() of a namespaced text.
HASHED_LOCKS = {
    "grid/grid/paper_trading.py": "(PAPER_LOCK_NAMESPACE, hashtext(symbol)): two-key space (D-3)",
    "grid/grid/footprint_lock.py": "(hashtext('grid-footprint:' || symbol), day ordinal): two-key space",
    "math/python/math_backtest/persistence/postgres_state_store.py": "hashtextextended(resource_key, 0)",
    "grid/grid/research_experiments.py": "hashtext('grid.research.lineage:' || lineage), xact lock per spec lineage",
    "grid/grid/research_campaigns.py": "hashtext('grid.research.campaign.submit'), one xact key for campaign submission; "
                                        "hashtext('grid.research.campaign:' || campaign_id), xact key per stable campaign id",
}
SCANNED = ("grid/grid", "grid/market_data", "grid/lab", "grid/strategies", "grid/scripts",
           "math/python", "uni", "terminan/terminan")


def _call_sites():
    out = set()
    for top in SCANNED:
        for path in (ROOT / top).rglob("*.py"):
            rel = path.relative_to(ROOT).as_posix()
            if "/tests/" in rel or "/test_" in rel or rel.split("/")[-1].startswith("test_"):
                continue
            if LOCK_CALL.search(path.read_text(encoding="utf-8", errors="replace")):
                out.add(rel)
    return out


def _constant(rel, name):
    text = (ROOT / rel).read_text(encoding="utf-8")
    match = re.search(rf"^{re.escape(name)}\s*=\s*(0x[0-9A-Fa-f]+|\d+)", text, re.M)
    assert match, f"{rel}: lock constant {name} not found"
    return int(match.group(1), 0)


def test_every_advisory_lock_call_site_is_registered():
    registered = set(SINGLE_KEY_LOCKS) | set(HASHED_LOCKS) | {SLOT_FILE}
    found = _call_sites()
    assert found - registered == set(), (
        "new pg_advisory_*lock call site: register its key in SINGLE_KEY_LOCKS/HASHED_LOCKS "
        "and docs/SYSTEM-CONSISTENCY-AUDIT.md so keys stay unique")
    assert registered - found == set(), "registered lock site no longer takes a lock"


def test_paper_lock_uses_the_two_key_form_with_a_namespace():
    """D-3: the per-symbol paper lock is (namespace int, hashtext(symbol)), not a
    single bigint hash that shares the space with the lock constants."""
    text = (ROOT / "grid/grid/paper_trading.py").read_text(encoding="utf-8")
    calls = re.findall(r"pg_advisory_xact_lock\(([^)]*)\)", text)
    assert calls == ["$1::int, hashtext($2"], calls
    namespace = _constant("grid/grid/paper_trading.py", "PAPER_LOCK_NAMESPACE")
    assert 0 < namespace < 2 ** 31
    assert "grid.paper:" not in text


def test_single_key_advisory_locks_are_unique():
    keys = {}
    for rel, entries in SINGLE_KEY_LOCKS.items():
        for name, value in entries:
            key = value if name is None else _constant(rel, name)
            if name is None:
                text = (ROOT / rel).read_text(encoding="utf-8")
                assert str(value) in text or hex(value) in text.lower(), f"{rel}: literal key {value} moved"
            assert key not in keys, f"advisory lock {key:#x} used by {rel} and {keys[key]}"
            keys[key] = rel
    base = _constant(SLOT_FILE, SLOT_NAME)
    for key, rel in keys.items():
        assert not base <= key < base + MAX_SLOTS, f"{rel} key {key:#x} inside archive slot range"
    # Every single-key constant fits PostgreSQL's bigint key.
    assert all(-2 ** 63 <= k < 2 ** 63 for k in keys)


class _PausedPool:
    """Answers only the runtime-gate read with PAUSED; any other database use fails."""

    def __init__(self):
        self.work = []

    async def fetchrow(self, sql, *args):
        if "grid_runtime_state" in sql:
            return {"state": "PAUSED", "requested_by": "test", "reason": None, "updated_at": None}
        self.work.append(sql)
        return None

    async def fetchval(self, sql, *args):
        self.work.append(sql)
        return None

    async def execute(self, sql, *args):
        self.work.append(sql)

    def acquire(self):
        raise AssertionError("database work while the fleet is paused")


def test_series_composition_does_no_db_work_while_paused(monkeypatch, tmp_path):
    from grid import series_research
    monkeypatch.setattr(series_research.settings, "scientific_composition_enabled", True)
    monkeypatch.setenv("ProgramData", str(tmp_path))  # no operator pause/stop flag files
    pool = _PausedPool()
    result = asyncio.run(series_research.SeriesResearch(pool).run_once())
    assert result == {"state": "PAUSED", "reasons": ["runtime_gate"]}
    assert pool.work == []


@pytest.fixture
def pg():
    dsn = os.environ.get("POSTGRES_DSN")
    if not dsn:
        pytest.skip("POSTGRES_DSN required")
    import asyncpg
    from grid.db import Database
    from grid.migrations import apply_migrations
    schema = "consistency_" + uuid.uuid4().hex[:10]
    loop = asyncio.new_event_loop()

    async def setup():
        admin = await asyncpg.connect(dsn)
        await admin.execute(f'CREATE SCHEMA "{schema}"')
        await admin.close()

        async def search_path(conn):
            await conn.execute(f'SET search_path TO "{schema}"')
        pool = await asyncpg.create_pool(dsn, min_size=1, max_size=3, setup=search_path)
        db = Database(); db.pool = pool
        await db.ensure_schema()
        await apply_migrations(pool)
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


@pytest.mark.parametrize("verified", [True, False])
def test_leading_quiet_minute_takes_previous_close_with_shared_precedence(pg, verified):
    """Both tables hold the minute before the window: the quiet fill uses the
    close that minute_source would pick for that minute (C-2, then S-2): the
    verified-archive trade candle; the kline when the trade candle's day is not
    verified (the window's own day is verified either way)."""
    from grid.compute_history import PREV_CLOSE_SQL, build_market_history
    # The tie-break is explicit, not a plan detail of the UNION.
    assert "ORDER BY ts DESC, pri LIMIT 1" in PREV_CLOSE_SQL
    loop, pool = pg
    day = date(2024, 3, 1)
    t0 = datetime(2024, 3, 1, 0, 0 if not verified else 10, tzinfo=timezone.utc)
    before = t0 - timedelta(minutes=1)

    async def scenario():
        await pool.execute("""INSERT INTO candles_1m(symbol,ts,open,high,low,close,buy_volume,sell_volume,delta,
          trade_count,quality_status,quality_reasons) VALUES('QTUSDT',$1,10,11,9,10.5,1,1,0,2,'ARCHIVE','[]'::jsonb)""",
                           before)
        await pool.execute("""INSERT INTO ohlcv_1m(symbol,ts,open,high,low,close,volume,turnover)
          VALUES('QTUSDT',$1,10,11,9,10.25,2,21)""", before)
        await pool.execute("""INSERT INTO archive_compaction_manifests(symbol,archive_date,source_sha256,
          source_rows,derived_candles,derived_footprint_rows,status) VALUES('QTUSDT',$1,'x',1,0,1,'VERIFIED')""", day)
        start = int(t0.timestamp() * 1000)
        reads = [await build_market_history(pool, "QTUSDT", start, start + 2 * 60_000) for _ in range(5)]
        return reads
    reads = loop.run_until_complete(scenario())
    for doc in reads:
        assert [c["close"] for c in doc["candles_1m"]] == (["10.5"] if verified else ["10.25"]) * 3
        assert all(c.get("quiet") is True for c in doc["candles_1m"])


def test_paper_cost_model_units_match_math_defaults():
    """Fees are fractions, slippage is in bps, on both sides of the Grid/Math boundary."""
    from decimal import Decimal
    from grid import paper_engine, paper_trading
    from math_paper.contracts import PAPER_POLICY_DEFAULTS
    policy = paper_engine.Policy()
    assert policy.taker_fee_rate == Decimal(PAPER_POLICY_DEFAULTS["fee_rate"])
    assert policy.fallback_slippage_bps == Decimal(PAPER_POLICY_DEFAULTS["slippage_bps"])
    seed = next(sql for sql in paper_trading.SCHEMA if sql.lstrip().startswith("INSERT INTO paper_accounts"))
    values = re.search(r"VALUES\('default',([^)]*)\)", seed).group(1).split(",")
    assert [Decimal(v) for v in values] == [Decimal(10000), policy.maker_fee_rate, policy.taker_fee_rate,
                                             policy.fallback_slippage_bps]


def test_micro_agent_hydration_horizon_follows_the_data_not_the_db_clock(pg):
    """K-1: signals of a replayed year-old period hydrate; the 7-day horizon is
    counted back from the newest checkpointed signal of each (symbol, agent)."""
    import ast
    tree = ast.parse((ROOT / "grid/grid/scientific_service.py").read_text(encoding="utf-8"))
    method = next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef)
                  and n.name == "_hydrate_micro_agents")
    used = next(n for n in ast.walk(method) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                and n.func.attr == "fetch").args[0].id
    from grid import scientific_service
    sql = getattr(scientific_service, used)
    assert "now()" not in sql
    loop, pool = pg
    newest = datetime(2025, 1, 10, tzinfo=timezone.utc)

    async def scenario():
        for days in (0, 3, 6, 8, 20):
            await pool.execute("""INSERT INTO micro_agent_signals(symbol,event_ts,agent,state,score,direction,features)
              VALUES('KUSDT',$1,'oi','IDLE',0,0,'{}'::jsonb)""", newest - timedelta(days=days))
        return await pool.fetch(sql, 0, None)
    rows = loop.run_until_complete(scenario())
    assert sorted((newest - r["event_ts"]).days for r in rows) == [0, 3, 6]
