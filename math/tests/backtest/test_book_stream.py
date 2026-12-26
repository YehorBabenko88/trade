"""The fast archive reader gives bit-for-bit the trades of the strategies' own passes."""
import json
import random

import pytest

from math_backtest import book_stream as bs
from math_backtest import density_bounce as db
from math_backtest import tape_scalp as ts
from math_backtest.journal import JournalError

DAY = 1_709_596_800_000
TICK = 10                                       # cents per tick: 0.10


def px(t):
    return f'{t * TICK // 100}.{t * TICK % 100:02d}'


def synthetic_day(messages=12_000, levels=200, seed=7):
    """Archive lines in Bybit's format: a snapshot, deltas every 100 ms, walls of >= 500k USD
    near the best price that are pulled later, gaps and fresh snapshots."""
    rnd = random.Random(seed)
    mid, bids, asks, walls = 300_000, {}, {}, {}

    def fill():
        for book, window in ((bids, range(mid - levels, mid)), (asks, range(mid + 1, mid + 1 + levels))):
            for t in window:
                book.setdefault(t, rnd.randint(1, 3000))
            for t in [t for t in book if t not in window]:
                del book[t]

    def line(kind, ts, b, a, u):
        side = lambda xs: [[px(t), f'{q / 1000:.3f}'] for t, q in xs]
        return json.dumps({'topic': f'orderbook.{levels}.BTCUSDT', 'type': kind, 'ts': ts,
                           'data': {'s': 'BTCUSDT', 'b': side(b), 'a': side(a), 'u': u, 'seq': ts // 7},
                           'cts': ts - 3}, separators=(',', ':')).encode() + b'\n'
    fill()
    ts = DAY - 50
    out = [line('snapshot', ts, sorted(bids.items(), reverse=True), sorted(asks.items()), 1)]
    for i in range(1, messages):
        step = rnd.randint(6_000, 30_000) if rnd.random() < 2e-4 else 100
        ts += step
        old_b, old_a = dict(bids), dict(asks)
        if rnd.random() < .08:
            mid += rnd.choice((-3, -2, -1, 1, 2, 3))
        fill()
        for _ in range(rnd.randint(5, 20)):
            bids[mid - rnd.randint(1, levels)] = rnd.randint(1, 3000)
            asks[mid + rnd.randint(1, levels)] = rnd.randint(1, 3000)
        if rnd.random() < .004:
            side = rnd.choice((0, 1))
            walls[(side, mid - rnd.randint(1, 15) if side == 0 else mid + rnd.randint(1, 15))] = rnd.randint(50, 3000)
        for (side, t), left in list(walls.items()):
            book = bids if side == 0 else asks
            if left <= 0 or t not in book:
                del walls[(side, t)]
                continue
            book[t] = 20_000 + (t * 7919) % 80_000 if left > 1 else rnd.randint(1, 3000)
            walls[(side, t)] = left - 1
        if step > 100 or rnd.random() < 1e-4:
            out.append(line('snapshot', ts, sorted(bids.items(), reverse=True), sorted(asks.items()), 1))
            continue
        db_ = [(t, q) for t, q in bids.items() if old_b.get(t) != q] + [(t, 0) for t in old_b if t not in bids]
        da = [(t, q) for t, q in asks.items() if old_a.get(t) != q] + [(t, 0) for t in old_a if t not in asks]
        out.append(line('delta', ts, sorted(db_, reverse=True), sorted(da), i))
    return out


def tape(end):
    """One-sided bursts of 20 s every 40 s, so the scalp sees flow."""
    rnd, t = random.Random(3), DAY - 60_000
    while t < end:
        t += rnd.randint(1, 120)
        if (t // 1000) % 40 < 20:
            side = 1 if (t // 40_000) % 2 else -1
            for _ in range(5):
                yield t, side * rnd.randint(1000, 9000) / 1000
        else:
            yield t, rnd.choice((1, -1)) * rnd.randint(1, 3000) / 1000


LEVELS = sorted([(DAY - 3_600_000, tf, kind, 29_990.0 + 0.5 * i) for i in range(40)
                 for tf in ('1h', '4h') for kind in ('HIGH', 'LOW')]
                + [(DAY - 7_200_000, '1d', 'HIGH', 30_400.0), (DAY - 7_200_000, '1d', 'LOW', 29_600.0)])
HOURLY = [[str(DAY - h * 3_600_000), str(30_000 + h)] for h in range(1, 170)]


@pytest.fixture(scope='module')
def day():
    return synthetic_day()


def test_density_day_is_identical(day):
    old = db.run_day(iter(day), DAY, HOURLY, strict=True)
    assert len(old[0]) > 20 and old[1]['gaps'] > 0
    for parse in (None, json.loads):
        assert bs.run_day(iter(day), DAY, HOURLY, strict=True, parse=parse) == old
    assert bs.run_day(iter(day), DAY, HOURLY) == db.run_day(iter(day), DAY, HOURLY)


def test_scalp_day_is_identical(day):
    end = DAY + len(day) * 100 + 600_000
    old = ts.replay(iter(day), tape(end), LEVELS, DAY)
    assert len(old[0]) > 0 and old[1]['reached'] > 0
    assert bs.replay(iter(day), tape(end), LEVELS, DAY) == old
    assert bs.replay(iter(day), tape(end), LEVELS, DAY, parse=json.loads) == old


def test_one_pass_gives_both_strategies_their_own_results(day):
    end = DAY + len(day) * 100 + 600_000
    both = bs.run_both(iter(day), DAY, HOURLY, tape(end), LEVELS)
    assert both == (db.run_day(iter(day), DAY, HOURLY, strict=True), ts.replay(iter(day), tape(end), LEVELS, DAY))
    assert len(both[0][0]) > 20 and len(both[1][0]) > 0


def test_messages_after_the_day_are_shared_but_an_older_book_cannot_be():
    lines = synthetic_day(messages=200)
    late = json.loads(lines[-1])
    after = dict(late, ts=DAY + 86_400_000 + 1_000)
    tail = [json.dumps(after).encode()]
    end = DAY + 600_000
    shared = bs.run_both(iter(lines + tail), DAY, HOURLY, tape(end), LEVELS)
    assert shared == (db.run_day(iter(lines + tail), DAY, HOURLY, strict=True),
                      ts.replay(iter(lines + tail), tape(end), LEVELS, DAY))
    # a message back inside the day after one past its end: the scalp's own book never saw the later one
    back = [json.dumps(dict(late, ts=late['ts'] + 100)).encode()]
    with pytest.raises(bs.NotShared):
        bs.run_both(iter(lines + tail + back), DAY, HOURLY, tape(end), LEVELS)


def test_refusals_stay_refusals():
    lines = synthetic_day(messages=50)
    for bad in ([b'{"type":"delta","ts":%d,"data":{"b":[],"a":[]}}' % DAY] + lines,
                [json.dumps({'type': 'odd', 'ts': DAY, 'data': {'b': [], 'a': []}}).encode()],
                [b'{"type":"snapshot","ts":1,"data":{"b":[],"a":[]}}'], []):
        with pytest.raises(JournalError):
            db.run_day(iter(bad), DAY)
        with pytest.raises(JournalError):
            bs.run_day(iter(bad), DAY)
    with pytest.raises(ValueError):                     # a damaged line, whichever parser
        bs.run_day(iter([b'{"type":']), DAY)


def test_parser_is_named():
    assert bs.PARSER in ('orjson', 'json')
    assert db.loads is ts.loads is bs.loads             # the strategies' own replays use it as well
