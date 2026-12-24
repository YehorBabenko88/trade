"""One small dataset in PostgreSQL, three readers of it, the same OHLCV.

Readers compared for 1m/5m/15m/1h (docs/SYSTEM-CONSISTENCY-AUDIT.md, section 5):

- Grid ``GET /market/v1/candles`` (SQL roll-up over ``candles_1m``);
- Grid ``compute_history`` document -> Math ``load_market_history`` -> Math ``roll_up``;
- ``history_analysis`` (the live feature/level pipeline replayed over history):
  1m feature ratios and the completed 1H HIGH/LOW levels.

Dataset (symbol SYNCUSDT, minutes 00:00..02:59 of two archive days):

- day 1 has a VERIFIED archive manifest: its absent minutes 01:07 and 01:15 are
  *quiet* (no trades). 01:07 lies inside its 5m/15m bucket, 01:15 opens both;
- day 2 has no manifest: its absent minute 01:07 is *missing*;
- day 1 minute 02:10 also has an exchange kline (``ohlcv_1m``) whose high differs
  from the trade candle: the verified trade candle wins (grid.minute_source);
- day 2 minute 02:10 has such a kline too: its trade candle is an unverified
  archive minute (DEGRADED), so the kline wins.

Since the shared minute source (S-1, S-2, S-4, S-5 fixed) every bucket agrees on
OHLCV and volume, including quiet and missing minutes; ``KNOWN_DAY1`` is empty.
A change on either side that adds a divergence fails here, so the audit and the
code cannot drift apart silently.
"""
import asyncio
import math
import os
import uuid
from datetime import date, datetime, timedelta, timezone

import pytest

SYMBOL = "SYNCUSDT"
DAY1, DAY2 = date(2024, 3, 1), date(2024, 3, 2)
NOW = datetime(2024, 3, 10, tzinfo=timezone.utc)
MINUTES = 180
QUIET = (67, 75)          # day 1, verified day: quiet
MISSING = (67,)           # day 2, unverified day: missing
KLINE_MINUTE, KLINE_HIGH_BUMP = 130, 10  # above any high of the day (amplitude 3)
TIMEFRAMES = {"1m": 1, "5m": 5, "15m": 15, "1h": 60}
TEST_LOCK = 0x7E5C0000 + os.getpid() % 0xFFFF
EPS = 1e-9


def at(day, minute):
    return datetime(day.year, day.month, day.day, tzinfo=timezone.utc) + timedelta(minutes=minute)


def ms(ts):
    return int(ts.timestamp() * 1000)


def path():
    """Deterministic candles per (day, minute); opens gap away from the previous close."""
    out, prev = {}, None
    for day in (DAY1, DAY2):
        for m in range(MINUTES):
            k = (day.toordinal() % 7) * 1440 + m
            close = round(100 + 3 * math.sin(k / 7), 2)
            open_ = round((prev if prev is not None else close) + 0.03, 2)
            out[(day, m)] = {"open": open_, "high": round(max(open_, close) + 0.05, 2),
                             "low": round(min(open_, close) - 0.05, 2), "close": close,
                             "buy": 1 + k % 3, "sell": 1}
            prev = close
    return out


@pytest.fixture
def env():
    dsn = os.environ.get("POSTGRES_DSN")
    if not dsn:
        pytest.skip("POSTGRES_DSN required for the synchronisation test")
    import asyncpg
    from grid.db import Database
    from grid.migrations import apply_migrations
    from grid.retention import ensure_retention_schema
    from grid.runtime_gate import ensure_runtime_gate, set_runtime_state

    schema = "mathsync_" + uuid.uuid4().hex[:10]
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


async def seed(pool, candles, derived_candles=1):
    rows = []
    for (day, m), c in candles.items():
        if (day == DAY1 and m in QUIET) or (day == DAY2 and m in MISSING):
            continue
        rows.append((SYMBOL, at(day, m), c["open"], c["high"], c["low"], c["close"], c["buy"], c["sell"],
                     c["buy"] - c["sell"], 3, c["close"]))
    await pool.executemany("""INSERT INTO candles_1m(symbol,ts,open,high,low,close,buy_volume,sell_volume,
      delta,trade_count,poc_price,quality_status,quality_reasons)
      VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,'ARCHIVE','[]'::jsonb)""", rows)
    for day in (DAY1, DAY2):
        c = candles[(day, KLINE_MINUTE)]
        await pool.execute("""INSERT INTO ohlcv_1m(symbol,ts,open,high,low,close,volume,turnover)
          VALUES($1,$2,$3,$4,$5,$6,$7,NULL)""", SYMBOL, at(day, KLINE_MINUTE), c["open"],
                           c["high"] + KLINE_HIGH_BUMP, c["low"], c["close"], c["buy"] + c["sell"])
    await pool.execute("INSERT INTO trade_archive_discovery(symbol,status) VALUES($1,'done')", SYMBOL)
    for day in (DAY1, DAY2):
        await pool.execute("INSERT INTO trade_archive_backfill(symbol,archive_date,status) VALUES($1,$2,'done')",
                           SYMBOL, day)
    await pool.execute("""INSERT INTO archive_compaction_manifests(symbol,archive_date,source_sha256,
      source_rows,derived_candles,derived_footprint_rows,status) VALUES($1,$2,'x',1,$3,1,'VERIFIED')""",
                       SYMBOL, DAY1, derived_candles)


async def grid_candles(pool, day, timeframe):
    """Grid's /market/v1/candles route, awaited directly on this event loop."""
    from grid.market_api import build_router
    router = build_router(lambda: pool, lambda token: None)
    route = next(r for r in router.routes if getattr(r, "path", "") == "/market/v1/candles")
    body = await route.endpoint(symbol=SYMBOL, timeframe=timeframe, limit=MINUTES, poc="0",
                                end_ms=ms(at(day, MINUTES - 1)), x_grid_token="")
    # Grid sends NUMERIC values as decimal strings (Math parses them to float).
    assert all(type(c[f]) is str for c in body["candles"] for f in ("o", "h", "l", "c", "v"))
    # ``limit`` counts buckets back from the end: keep this day's window only.
    return {c["t"]: {**c, **{f: float(c[f]) for f in ("o", "h", "l", "c", "v")}} for c in body["candles"]
            if c["t"] >= ms(at(day, 0))}


async def math_candles(pool, day):
    """Grid's history document, loaded and rolled up by Math."""
    from grid.compute_history import build_market_history
    from math_backtest.market_store import load_market_history, roll_up
    doc = await build_market_history(pool, SYMBOL, ms(at(day, 0)), ms(at(day, MINUTES - 1)))
    store = load_market_history(doc)
    # DEGRADED minutes are present (coverage) but skipped for signals by default.
    minutes = list(store.iter_candles(SYMBOL, "1m", include_degraded=True))
    return doc, {tf: {c.open_time: c for c in roll_up(minutes, tf)} for tf in TIMEFRAMES}


def divergences(grid, math_):
    """{(timeframe, minute-of-day): set(fields)} where the two readers disagree."""
    out = {}
    for tf in TIMEFRAMES:
        for t in sorted(set(grid[tf]) | set(math_[tf])):
            key = (tf, (t // 60_000) % 1440)
            g, m = grid[tf].get(t), math_[tf].get(t)
            if g is None or m is None:
                out[key] = {"only_math" if g is None else "only_grid"}
                continue
            fields = {f for f, gf, mf in (("open", "o", m.open), ("high", "h", m.high), ("low", "l", m.low),
                                          ("close", "c", m.close), ("volume", "v", m.volume))
                      if abs(g[gf] - mf) > EPS}
            if fields:
                out[key] = fields
    return out


# Divergences between Grid /candles and Math roll_up. Formerly pinned here:
# S-1 (quiet minutes only in Math: 1m 01:07/01:15, 5m/15m 01:15 open) and S-2
# (kline precedence: 02:10 high on 1m/5m, 02:00 on 15m/1h). Both readers now go
# through grid.minute_source, so the agreed behaviour is: no divergence at all.
KNOWN_DAY1 = {}


def _check_known(found, known):
    assert set(found) == set(known), f"divergence set changed: {sorted(found.items())}"
    for key, expected in known.items():
        if isinstance(expected, str):  # must include this field, may move high/low too
            assert expected in found[key] and found[key] <= {"open", "high", "low"}, (key, found[key])
        else:
            assert found[key] == expected, (key, found[key])


def test_grid_candles_math_rollup_and_history_analysis_agree(env):
    from grid.history_analysis import HistoryAnalysis
    from math_backtest.market_store import load_market_history
    loop, pool = env
    run = loop.run_until_complete
    candles = path()
    run(seed(pool, candles))

    # --- Grid /candles vs Grid history document -> Math roll_up -------------
    grid1 = {tf: run(grid_candles(pool, DAY1, tf)) for tf in TIMEFRAMES}
    grid2 = {tf: run(grid_candles(pool, DAY2, tf)) for tf in TIMEFRAMES}
    doc1, math1 = run(math_candles(pool, DAY1))
    doc2, math2 = run(math_candles(pool, DAY2))

    quiet = [c for c in doc1["candles_1m"] if c.get("quiet")]
    assert [(c["open_time"] - ms(at(DAY1, 0))) // 60_000 for c in quiet] == list(QUIET)
    assert all(c["open"] == c["close"] and c["volume"] == "0" for c in quiet)
    assert not any(c.get("quiet") for c in doc2["candles_1m"])
    assert len(doc2["candles_1m"]) == MINUTES - len(MISSING)

    _check_known(divergences(grid1, math1), KNOWN_DAY1)
    # The missing minute (unverified day): both readers omit it, OHLCV agrees;
    # the day-2 kline beats the DEGRADED trade candle in both.
    assert divergences(grid2, math2) == {}
    k2 = ms(at(DAY2, KLINE_MINUTE))
    assert grid2["1m"][k2]["h"] == candles[(DAY2, KLINE_MINUTE)]["high"] + KLINE_HIGH_BUMP
    assert grid2["1m"][k2]["quality"] == "KLINE" and math2["1m"][k2].quality == "KLINE"

    # Quiet minutes: a flat candle at the previous close with quiet=true in both.
    for m in QUIET:
        g = grid1["1m"][ms(at(DAY1, m))]
        assert g["quiet"] is True and g["quality"] == "QUIET" and g["v"] == 0
        assert g["o"] == g["c"] == candles[(DAY1, m - 1)]["close"]
    # v2 quality per minute (S-5): verified archive, quiet, unverified -> DEGRADED.
    q1 = {(c["open_time"] - ms(at(DAY1, 0))) // 60_000: c["quality"] for c in doc1["candles_1m"]}
    assert {q for m, q in q1.items() if m not in QUIET} == {"ARCHIVE_VERIFIED"}
    assert {q1[m] for m in QUIET} == {"QUIET"}
    q2 = {(c["open_time"] - ms(at(DAY2, 0))) // 60_000: c["quality"] for c in doc2["candles_1m"]}
    assert set(q2.values()) == {"DEGRADED", "KLINE"} and q2[KLINE_MINUTE] == "KLINE"
    assert doc1["schema"] == "math.backtest.market-history.v2"
    # Signals skip DEGRADED minutes by default; coverage counts them.
    store2 = load_market_history(doc2)
    assert [c.open_time for c in store2.iter_candles(SYMBOL, "1m")] == [k2]
    assert store2.coverage(SYMBOL).count == MINUTES - len(MISSING)

    # Time alignment: every reader keys a bucket by its open (UTC, epoch-aligned).
    for tf, n in TIMEFRAMES.items():
        assert all(t % (n * 60_000) == 0 for t in grid1[tf]) and set(grid1[tf]) == set(math1[tf])

    # S-3, named: Grid ``closed`` = bucket closed in the stored data (``complete``
    # is its deprecated alias); Grid ``full`` = every minute present = Math
    # ``complete``. The missing minute shows the difference; a quiet minute is present.
    b65 = ms(at(DAY2, 65))
    assert grid2["5m"][b65]["minutes"] == 4 and grid2["5m"][b65]["closed"] is True
    assert grid2["5m"][b65]["full"] is False and math2["5m"][b65].complete is False
    assert math2["1h"][ms(at(DAY2, 60))].complete is False and grid2["1h"][ms(at(DAY2, 60))]["full"] is False
    q65 = ms(at(DAY1, 65))
    assert grid1["5m"][q65]["minutes"] == 5 and grid1["5m"][q65]["quiet_minutes"] == 1
    assert grid1["5m"][q65]["full"] is True and math1["5m"][q65].complete is True
    for grid, maths in ((grid1, math1), (grid2, math2)):
        for tf in TIMEFRAMES:
            assert all(grid[tf][t]["full"] == maths[tf][t].complete for t in grid[tf]), tf

    # --- history_analysis over the same rows --------------------------------
    result = run(HistoryAnalysis(pool, lock_key=TEST_LOCK).run_once(NOW))
    # Quiet minutes are real minutes (S-4): analyzed like the others. Day 1 is a
    # verified archive day with no trades after 02:59, so its remaining 1260
    # minutes are quiet too (they lie between stored minutes of day 1 and day 2).
    assert result[SYMBOL] == (1440 + MINUTES - len(MISSING), "recent_minutes")
    # D-2: the replay marks how far its derived rows are final (retention_v2 consumer).
    marks = run(pool.fetch("""SELECT dataset,consumed_through FROM consumer_watermarks
      WHERE consumer='history_analysis' AND symbol=$1""", SYMBOL))
    assert {r["dataset"]: r["consumed_through"] for r in marks} == {
        ds: at(DAY2, MINUTES - 1) for ds in ("market_features_1m", "level_events", "poc_lifecycle")}
    rows = run(pool.fetch("""SELECT ts,eligible,quality_status,(features->>'range_pct')::float8 r,
      (features->>'return_1m')::float8 ret FROM market_features_1m WHERE symbol=$1 ORDER BY ts""", SYMBOL))
    feats = {r["ts"]: r for r in rows}
    for day, grid in ((DAY1, grid1), (DAY2, grid2)):
        for t, c in grid["1m"].items():
            if (day, t) == (DAY2, k2):
                # Features need trade fields: they read the (ineligible) trade candle,
                # the price readers the kline that wins over it.
                continue
            f = feats[datetime.fromtimestamp(t / 1000, timezone.utc)]
            assert abs(f["r"] - (c["h"] - c["l"]) / c["c"]) < 1e-12, t
            prev = feats.get(datetime.fromtimestamp((t - 60_000) / 1000, timezone.utc))
            if f["eligible"] and prev is not None and prev["eligible"]:
                assert abs(f["ret"] - (c["c"] / grid["1m"][t - 60_000]["c"] - 1)) < 1e-12, t
    # Verified archive and quiet minutes are GOOD; unverified ones stay ARCHIVE (ineligible).
    day1 = [r for r in rows if r["ts"].date() == DAY1]
    assert len(day1) == 1440
    assert all(r["quality_status"] == "GOOD" for r in day1)
    day2 = [r for r in rows if r["ts"].date() == DAY2]
    assert not any(r["eligible"] for r in day2)
    # Post-gap minutes (after the missing minute) are DEGRADED, the rest ARCHIVE.
    assert {r["ts"] for r in day2 if r["quality_status"] != "ARCHIVE"} == {at(DAY2, 68)}
    # S-4 fixed: a verified quiet minute is no gap; the next minute stays usable.
    for m in QUIET:
        assert feats[at(DAY1, m)]["eligible"] and feats[at(DAY1, m)]["r"] < 1e-12
        assert feats[at(DAY1, m + 1)]["quality_status"] == "GOOD" and feats[at(DAY1, m + 1)]["eligible"]

    levels = run(pool.fetch("""SELECT source_ts,level_kind,price FROM historical_levels
      WHERE symbol=$1 AND timeframe='1H'""", SYMBOL))
    hl = {(ms(r["source_ts"]), r["level_kind"]): float(r["price"]) for r in levels}
    completed = [(DAY1, 60 * h) for h in range(24)] + [(DAY2, 0), (DAY2, 60)]
    assert {t for t, _ in hl} == {ms(at(d, m)) for d, m in completed}
    last1 = candles[(DAY1, MINUTES - 1)]["close"]
    for h in range(3, 24):  # quiet hours: flat at day 1's last close
        assert hl[(ms(at(DAY1, 60 * h)), "HIGH")] == hl[(ms(at(DAY1, 60 * h)), "LOW")] == last1
    for day, minute in completed[:3] + completed[-2:]:
        t = ms(at(day, minute))
        grid = grid1 if day == DAY1 else grid2
        assert abs(hl[(t, "HIGH")] - grid["1h"][t]["h"]) < EPS and abs(hl[(t, "LOW")] - grid["1h"][t]["l"]) < EPS
        maths = math1 if day == DAY1 else math2
        assert abs(hl[(t, "HIGH")] - maths["1h"][t].high) < EPS and abs(hl[(t, "LOW")] - maths["1h"][t].low) < EPS
    # Formerly S-2: the replayed 1H level followed candles_1m, Math the kline.
    # Now the verified trade candle wins for both.
    t120 = ms(at(DAY1, 120))
    assert abs(math1["1h"][t120].high - max(candles[(DAY1, m)]["high"] for m in range(120, MINUTES))) < EPS


def test_level_warmup_uses_the_same_precedence_as_compute_history(env):
    """Formerly S-2 (warm-up preferred candles_1m, compute_history ohlcv_1m).
    Both now use grid.minute_source: a verified trade candle beats the kline,
    a kline beats a DEGRADED (unverified) trade candle."""
    from grid.derived_pipeline import DerivedPipeline
    loop, pool = env
    run = loop.run_until_complete
    candles = path()
    run(seed(pool, candles))
    for day, bumped in ((DAY1, False), (DAY2, True)):
        derived = DerivedPipeline(pool)
        run(derived._warm_generator(SYMBOL, at(day, KLINE_MINUTE + 5)))
        warm = derived.levels.generator.current[(SYMBOL, "1H")]
        stored = max(candles[(day, m)]["high"] for m in range(120, KLINE_MINUTE + 5))
        expected = candles[(day, KLINE_MINUTE)]["high"] + KLINE_HIGH_BUMP if bumped else stored
        assert abs(warm["high"] - expected) < EPS, day
        _, maths = run(math_candles(pool, day))
        math_high = max(maths["1m"][ms(at(day, m))].high for m in range(120, KLINE_MINUTE + 5))
        assert abs(math_high - expected) < EPS


def test_quiet_minutes_need_the_days_candles_still_stored(env):
    """S-6: after retention deleted a verified day's candles_1m (partly or
    wholly), its absent minutes are missing, not quiet."""
    loop, pool = env
    run = loop.run_until_complete
    candles = path()
    # The manifest says the archive produced more candles than are stored now.
    run(seed(pool, candles, derived_candles=MINUTES))
    doc, maths = run(math_candles(pool, DAY1))
    assert not any(c.get("quiet") for c in doc["candles_1m"])
    assert len(doc["candles_1m"]) == MINUTES - len(QUIET)
    grid = run(grid_candles(pool, DAY1, "1m"))
    assert not any(c.get("quiet") for c in grid.values()) and len(grid) == MINUTES - len(QUIET)
    # Retention wiped the whole day: nothing is invented for it.
    run(pool.execute("DELETE FROM candles_1m WHERE symbol=$1 AND ts>=$2 AND ts<$3",
                     SYMBOL, at(DAY1, 0), at(DAY2, 0)))
    doc, _ = run(math_candles(pool, DAY1))
    assert [c["quality"] for c in doc["candles_1m"]] == ["KLINE"]


def test_history_document_v1_on_request(env):
    """Grid can still send v1 (no ``quality``) to Math older than v2."""
    from grid.compute_history import build_market_history
    from math_backtest.market_store import load_market_history
    loop, pool = env
    run = loop.run_until_complete
    run(seed(pool, path()))
    v1 = run(build_market_history(pool, SYMBOL, ms(at(DAY1, 0)), ms(at(DAY1, MINUTES - 1)), "v1"))
    v2 = run(build_market_history(pool, SYMBOL, ms(at(DAY1, 0)), ms(at(DAY1, MINUTES - 1))))
    assert v1["schema"] == "math.backtest.market-history.v1"
    assert [{k: x for k, x in c.items() if k != "quality"} for c in v2["candles_1m"]] == v1["candles_1m"]
    assert [c.close for c in load_market_history(v1).iter_candles(SYMBOL)] == \
           [c.close for c in load_market_history(v2).iter_candles(SYMBOL)]
