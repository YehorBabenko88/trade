"""Cluster bars and patterns: aggregation, causality, storage, live = history."""
import asyncio
import gzip
import math
import os
import random
from datetime import date, datetime, timedelta, timezone

import pytest

from grid import cluster_bars as cb
from grid import cluster_history as ch
from grid import cluster_patterns as cp

DAY = date(2024, 3, 2)
D0 = ch.day_ms(DAY)
MIN = cb.MIN_MS


def make_trades(day0=D0, seed=1, per_minute=6, minutes=1440, price=60_000.0):
    rng = random.Random(seed)
    out = []
    for m in range(minutes):
        for k in range(per_minute):
            price = max(50_000.0, price + rng.gauss(0, 12))
            out.append((day0 + m * MIN + k * 60_000.0 / per_minute, round(price, 1), round(rng.uniform(.001, 3), 3), rng.random() < .5))
    return out


@pytest.mark.parametrize("price,step", [(100_000, 10), (60_000, 5), (4_000, .5), (17_000, 2), (0.5, .00005)])
def test_step_is_about_one_basis_point(price, step):
    assert math.isclose(cb.nice_step(price), step)


def test_every_timeframe_keeps_the_volume_and_the_extremes():
    trades = make_trades()
    bars = cb.from_trades(trades, D0)
    buy = math.fsum(q for _, _, q, b in trades if b)
    sell = math.fsum(q for _, _, q, b in trades if not b)
    for tf, minutes in cb.TIMEFRAMES.items():
        got = bars[tf]
        assert len(got) == 1440 // minutes and all(b.complete for b in got)
        assert math.isclose(math.fsum(b.buy for b in got), buy) and math.isclose(math.fsum(b.sell for b in got), sell)
        assert sum(b.trades for b in got) == len(trades)
        assert max(b.high for b in got) == max(p for _, p, _, _ in trades)
        for b in got:
            assert b.first * b.step <= b.low + 1e-6 and b.high < (b.first + len(b.buys)) * b.step + 1e-6
    # The delta path of an hour equals the one computed from its trades.
    run = hi = lo = None
    for t, _, q, b in (x for x in trades if x[0] < D0 + 60 * MIN):
        run = (run or 0) + (q if b else -q)
        hi, lo = run if hi is None else max(hi, run), run if lo is None else min(lo, run)
    assert math.isclose(bars["1h"][0].delta_high, hi) and math.isclose(bars["1h"][0].delta_low, lo)


def test_stored_cells_give_the_same_bars_as_the_trades():
    trades = make_trades(seed=5)
    want = cb.from_trades(trades, D0)
    cells, candles = {}, {}
    for t, p, q, b in trades:
        m = int(t // MIN) * MIN
        c = cells.setdefault((m, p), [0.0, 0.0])
        c[not b] += q
        k = candles.setdefault(m, [m, p, p, p, p, 0, True])
        k[2], k[3], k[4], k[5] = max(k[2], p), min(k[3], p), p, k[5] + 1
    got = cb.from_cells([(t, p, b, s) for (t, p), (b, s) in cells.items()], [tuple(k) for k in candles.values()],
                        want["5m"][0].step, "5m", "footprint")
    for tf in cb.TIMEFRAMES:
        for a, b in zip(want[tf], got[tf], strict=True):
            assert (a.t, a.open, a.high, a.low, a.close, a.first, a.trades) == (b.t, b.open, b.high, b.low, b.close, b.first, b.trades)
            assert b.buys == pytest.approx(a.buys) and b.sells == pytest.approx(a.sells)
            assert b.complete and b.big_buy is None and b.delta_high is None     # unknown, not zero


def test_a_bar_with_a_missing_minute_is_not_complete():
    candles = [(D0 + m * MIN, 100.0, 101.0, 99.0, 100.0, 5, m != 7) for m in range(15) if m != 2]
    cells = [(D0 + m * MIN, 100.0, 1.0, 1.0) for m in range(15)]
    bars = cb.from_cells(cells, candles, 1.0, "5m", "footprint")
    assert [b.complete for b in bars["5m"]] == [False, False, True] and not bars["15m"][0].complete
    assert cb.from_cells(cells, candles, 1.0, "5m", "footprint", now_ms=D0 + 12 * MIN)["15m"] == []


def test_trade_file_newest_first_and_without_volume(tmp_path):
    head = "timestamp,symbol,side,size,price,tickDirection\n"
    rows = [f"{D0 / 1000 + i},BTCUSDT,{'Buy' if i % 2 else 'Sell'},{i % 5},{60000 + i},x\n" for i in range(20)]
    path = tmp_path / "day.gz"
    with gzip.open(path, "wt", newline="") as f:
        f.write(head + "".join(reversed(rows)))
    got = cb.read_trades(path)
    assert [t for t, *_ in got] == sorted(t for t, *_ in got) and len(got) == 16 and got[0] == (D0 + 1000.0, 60001.0, 1.0, True)


def quiet(n=60, t0=D0, price=100.0, vol=10.0):
    """Balanced bars: ten levels, small alternating delta."""
    out = []
    for i in range(n):
        e = .02 if i % 2 else -.02
        out.append(cb.Bar("5m", t0 + i * 5 * MIN, 1.0, price, price + 9.5, price, price + 5, int(price),
                          [vol * (1 + e)] * 10, [vol * (1 - e)] * 10, 100, 4.0 if e > 0 else 1.0, -1.0 if e > 0 else -4.0, 1.0 + e, 1.0, 5))
    return out


def found(bars, name, days=()):
    return [(e.direction, e.price) for e in cp.detect(bars, len(bars) - 1, days) if e.pattern == name]


def test_patterns_say_what_their_names_say():
    base = quiet()
    assert cp.detect(base, len(base) - 1) == []
    b = base[-1]
    for i in range(3, 6):
        b.buys[i] = 40.0
        b.sells[i - 1] = 5.0
    assert found(base, "stacked_imbalance") == [(1, 103.0)]              # once per stack, at its low edge

    bars = quiet()
    b = bars[-1]
    b.sells[:3], b.close = [90.0, 80.0, 60.0], 109.0                      # sold into the low, closed at the high
    assert found(bars, "absorption") == [(1, 100.0)]

    bars = quiet()
    b = bars[-1]
    b.high, b.first, b.buys, b.sells = 110.5, 101, [20, 20, 20, 20, 20, 20, 9, 5, 2, .5], [20, 20, 20, 20, 20, 20, 9, 5, 2, .5]
    assert found(bars, "exhaustion") == [(-1, 110.5)]
    b.buys, b.sells = [10.0] * 9 + [30.0], [10.0] * 9 + [30.0]
    assert found(bars, "unfinished_auction") == [(1, 110.5)]

    bars = quiet()
    a, b = bars[-2:]
    a.buys, a.close, a.open = [30.0] * 10, 109.0, 100.0
    b.close = 99.0
    b.low = 98.0
    assert found(bars, "trapped") == [(-1, 109.5)]

    bars = quiet()
    bars[-1].big_buy = 50.0
    assert found(bars, "big_trades") == [(1, 105.0)]


def test_levels_of_earlier_days():
    day = cb.Bar("1d", D0 - cb.DAY_MS, 1.0, 90, 112, 90, 100, 90, [1.0] * 5 + [30.0] * 13 + [1.0] * 4, [1.0] * 22, 1, minutes=1440)
    poc, val, vah = cp.levels(day)
    bars = quiet()
    b = bars[-1]
    b.close, b.buys = vah + 1, [12.0] * 10
    assert found(bars, "value_breakout", [day]) == [(1, vah)]
    far = cb.Bar("1d", D0 - 2 * cb.DAY_MS, 1.0, 130, 135, 126, 130, 126, [1, 1, 50, 1, 1], [1, 1, 50, 1, 1], 1, minutes=1440)
    near = cb.Bar("1d", D0 - cb.DAY_MS, 1.0, 100, 110, 99, 100, 99, [5.0] * 11, [5.0] * 11, 1, minutes=1440)
    bars = quiet()
    bars[-1].high = 129.0
    assert (-1, 128.5) in found(bars, "naked_poc", [far, near])
    bars[-9].high = 129.0                                                  # touched earlier today: no longer naked
    assert (-1, 128.5) not in found(bars, "naked_poc", [far, near])


def test_nothing_is_known_before_its_bar_closed():
    """Cutting the future off changes no event, and the past window is all that counts."""
    bars = cb.from_trades(make_trades(seed=3, per_minute=20), D0)["5m"]
    some = 0
    for i in range(120, 288, 3):
        whole = cp.detect(bars, i)
        assert whole == cp.detect(bars[:i + 1], i)
        some += len(whole)
    assert some > 20


@pytest.fixture
def dsn():
    value = os.environ.get("POSTGRES_DSN")
    if not value:
        pytest.skip("POSTGRES_DSN required for cluster history tests")
    return value


def test_stored_history_equals_the_live_one(dsn, tmp_path):
    symbol = f"CLUSTER{os.getpid()}"

    async def go():
        import asyncpg
        async with asyncpg.create_pool(dsn, min_size=1, max_size=3) as pool:
            from grid.db import Database
            db = Database(); db.pool = pool
            await db.ensure_schema()
            from grid.migrations import apply_migrations
            from grid.retention import ensure_retention_schema
            await ensure_retention_schema(pool)
            await apply_migrations(pool)
            days = [DAY + timedelta(days=i) for i in range(3)]
            folder = tmp_path / "trade-history" / symbol
            folder.mkdir(parents=True)
            everything = []
            for i, d in enumerate(days):
                trades = make_trades(ch.day_ms(d), seed=i, per_minute=4)
                everything += trades
                with gzip.open(folder / f"{d}.gz", "wt", newline="") as f:
                    f.write("timestamp,symbol,side,size,price\n" + "".join(
                        f"{t / 1000:.4f},{symbol},{'Buy' if b else 'Sell'},{q},{p}\n" for t, p, q, b in trades))
            cells, candles = {}, {}
            for t, p, q, b in everything:
                m = int(t // MIN) * MIN
                c = cells.setdefault((m, p), [0.0, 0.0]); c[not b] += q
                k = candles.setdefault(m, [p, p, p, p, 0]); k[1], k[2], k[3], k[4] = max(k[1], p), min(k[2], p), p, k[4] + 1
            await pool.executemany("INSERT INTO footprint_1m(symbol,ts,price,buy_volume,sell_volume) VALUES($1,$2,$3::float8::numeric,$4::float8::numeric,$5::float8::numeric)",
                                   [(symbol, ch.at(t), p, b, s) for (t, p), (b, s) in cells.items()])
            await pool.executemany("""INSERT INTO candles_1m(symbol,ts,open,high,low,close,trade_count,quality_status)
              VALUES($1,$2,$3::float8::numeric,$4::float8::numeric,$5::float8::numeric,$6::float8::numeric,$7,'GOOD')""", [(symbol, ch.at(t), *k) for t, k in candles.items()])
            try:
                assert await ch.pending_days(pool, symbol, tmp_path) == [(d, "trades") for d in reversed(days)]
                for d in days[:2]:
                    await ch.build(pool, symbol, d, "trades", tmp_path)
                await ch.update_patterns(pool, symbol)
                # The third day arrives live, in steps of 7 to 200 minutes, then from its file.
                start, now, rng = ch.day_ms(days[2]), ch.day_ms(days[2]), random.Random(1)
                while now < start + cb.DAY_MS:
                    now = min(now + rng.choice((7, 33, 200)) * MIN, start + cb.DAY_MS)
                    await ch.update_live(pool, symbol, now + ch.LIVE_DELAY_MS)
                bars = "SELECT tf,ts,open,high,low,close,poc,vah,val,trades,complete,round(buy_volume::numeric,1) b FROM cluster_bars WHERE symbol=$1 ORDER BY tf,ts"
                events = "SELECT tf,ts,pattern,direction,round(price::numeric,6) p,known_at FROM cluster_events WHERE symbol=$1 AND pattern NOT IN ('big_trades','delta_reversal') ORDER BY 1,2,3,4,5"
                live = await pool.fetch(bars, symbol), await pool.fetch(events, symbol)
                assert await ch.update_live(pool, symbol, now + ch.LIVE_DELAY_MS) == 0
                await ch.build(pool, symbol, days[2], "trades", tmp_path)
                await ch.update_patterns(pool, symbol)
                again = await pool.fetch(bars, symbol), await pool.fetch(events, symbol)
                assert [(a, b) for x, y in zip(live, again) for a, b in zip(x, y, strict=True) if a != b] == []
                assert len(live[0]) == 3 * (288 + 96 + 24 + 6 + 1) and len(live[1]) > 50
                assert not await pool.fetchval("SELECT count(*) FROM cluster_events WHERE symbol=$1 AND known_at<=ts", symbol)
                assert await ch.pending_days(pool, symbol, tmp_path) == []
            finally:
                for t in ("cluster_bars", "cluster_events", "cluster_days", "footprint_1m", "candles_1m"):
                    await pool.execute(f"DELETE FROM {t} WHERE symbol=$1", symbol)
    asyncio.run(go())
