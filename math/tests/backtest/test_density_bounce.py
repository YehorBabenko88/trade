import csv
import json
import zipfile

import pytest

from math_backtest import density_bounce as d
from math_backtest.journal import TRADE_COLUMNS, JournalError

DAY = 1_700_006_400_000
WALL = 99_990.0                        # bid density, ten ticks of 1 under the best bid
V = 'R050_A05_TP100'


class Book:
    """A synthetic order book around 100,000 with tick 1; sizes in BTC."""

    def __init__(self, start=DAY):
        self.day, self.ts = d.DensityDay(), start
        bids = [[str(100_000 - i), '0.1'] for i in range(60)]
        self.day.message('snapshot', self.ts, bids + [[str(int(WALL)), '20']],
                         [[str(100_001 + i), '0.1'] for i in range(60)])

    def send(self, bids=(), asks=(), wait=100):
        self.ts += wait
        self.day.message('delta', self.ts, [[str(p), str(q)] for p, q in bids], [[str(p), str(q)] for p, q in asks])

    def idle(self, ms):
        for _ in range(ms // 1000):
            self.send(wait=1000)

    def fall(self, ask):
        """Everything down to ``ask`` is sold into: bids from there on are gone."""
        best = self.day.best[1]
        self.send([(p, 0) for p in range(ask, int(best))], [(p, .1) for p in range(ask, int(best))])

    def rise(self, bid):
        best = self.day.best[0]
        self.send([(p, .1) for p in range(int(best) + 1, bid + 1)], [(p, 0) for p in range(int(best) + 1, bid + 1)])

    def of(self, name):
        return [t for t in self.day.trades if t['variant'] == name]


def armed():
    b = Book()
    b.idle(6000)
    assert b.day.counts['densities'] == 1
    return b


def entered():
    b = armed()
    b.send(wait=200)
    b.fall(99_991)                     # reaches the order one tick in front of the density
    assert [o.trade is not None for o in b.day.orders if o.variant == V] == [True]
    return b


def test_density_needs_age_and_size():
    b = Book()
    b.idle(4000)
    assert b.day.counts['densities'] == 0
    b.idle(2000)
    assert b.day.counts['densities'] == 1
    assert {o.price for o in b.day.orders if o.kind != 'CONTROL'} == {WALL + 1}
    assert {o.price for o in b.day.orders if o.kind == 'CONTROL'} == {100_010.0}
    assert not any('A60' in o.variant for o in b.day.orders)
    b.idle(60_000)
    assert any('A60' in o.variant for o in b.day.orders)
    assert len([o for o in b.day.orders if o.variant == V]) == 1       # once per density


def test_order_is_not_filled_before_the_price_reaches_it():
    b = armed()
    b.send(wait=200)
    b.fall(99_992)
    assert all(o.trade is None for o in b.day.orders)


def test_take_profit_pays_the_maker_fee():
    b = entered()
    b.send(asks=[(101_060, .1)])
    b.rise(101_045)
    t, = b.of(V)
    assert (t['direction'], t['level_type'], t['exit_reason'], t['timeframe']) == ('LONG', 'BID', 'TP', '1-3M')
    assert t['exit_price'] == t['take_profit'] == 101_032
    assert t['fees'] == pytest.approx(100 * .0002 * (1 + 101_032 / 99_991))
    assert t['net_pnl'] >= .01 * t['notional']
    assert b.day.counts['reached'] == 1 and b.day.counts['pulled'] == 0


def test_strict_book_targets_are_fee_aware_and_deltas_cannot_heal_a_gap():
    book = Book()
    book.day.strict = True
    book.idle(6000)
    orders = [order for order in book.day.orders if order.variant.endswith("TP100")]
    assert orders and {order.side for order in orders} == {-1, 1}
    for order in orders:
        ratio = order.tp / order.price
        assert order.side * (ratio - 1) - .0002 * (1 + ratio) >= .01
    book.send(wait=d.GAP_MS + 1)
    assert book.day.needs_snapshot and not book.day.orders
    book.send(wait=100)
    assert book.day.needs_snapshot


def test_no_variant_aims_below_one_percent_net():
    b = armed()
    b.idle(60_000)
    assert {o.variant for o in b.day.orders} == set(d.variants()) and min(v[2] for v in d.variants().values()) == .01
    for o in b.day.orders:
        ratio = o.tp / o.price
        assert o.side * (ratio - 1) - .0002 * (1 + ratio) >= .01


def test_leaves_one_latency_after_the_density_is_gone_but_hold_stays():
    b = entered()
    b.send([(int(WALL), 1)])
    assert not b.of(V)
    b.send([(99_989, .1)], wait=100)
    t, = b.of(V)
    assert (t['exit_reason'], t['exit_price']) == ('WALL_GONE', b.day.best[0])
    assert not b.of('HOLD_TP100')


def test_pulled_density_cancels_after_the_latency():
    b = armed()
    b.send([(int(WALL), 0)], wait=100)
    assert b.day.counts['pulled'] == 1
    assert any(o.variant == V for o in b.day.orders)                   # the cancellation is still on its way
    b.send(wait=100)
    assert not b.day.orders


def test_density_outside_the_recorded_levels_is_unknown_not_gone():
    b = armed()
    b.day.books[0].clear()
    b.day.books[0][100_000.0] = .1
    b.day.best[0] = 100_000.0
    b.send(wait=100)
    assert b.day.counts['pulled'] == 0 and WALL in b.day.walls[0]


def test_stop_is_a_market_exit():
    b = entered()
    b.send([(p, 0) for p in range(99_941, 99_991)] + [(99_935, .1)])
    b.send(wait=100)
    t, = b.of('HOLD_TP200')
    assert t['exit_reason'] == 'SL' and t['net_pnl'] < -.05


def test_gap_and_day_end_close_positions():
    b = entered()
    b.send(wait=d.GAP_MS + 1)
    assert {t['exit_reason'] for t in b.day.trades} == {'GAP'} and not b.day.orders
    b = entered()
    assert {t['exit_reason'] for t in b.day.finish()} == {'DAY_END'}


def test_time_limit_and_old_messages():
    b = entered()
    before = dict(b.day.books[0])
    b.day.message('delta', b.ts - 50, [['100000', '9']], [])
    assert b.day.books[0] == before
    b.idle(d.LIFE_MS + 2000)
    assert {t['exit_reason'] for t in b.of('HOLD_TP200')} == {'TIME'}


def test_context_uses_closed_hours_only():
    hourly = [[DAY + h * d.HOUR_MS, 100.0 + (h % 2)] for h in range(-168, 24)]
    c = d.day_context(hourly, DAY)
    assert c(DAY)[0] == pytest.approx(.00995, rel=.05)
    changed = [r if r[0] != DAY + 5 * d.HOUR_MS else [r[0], 500.0] for r in hourly]
    k = d.day_context(changed, DAY)
    assert k(DAY + 6 * d.HOUR_MS - 1) == c(DAY + 6 * d.HOUR_MS - 1) and k(DAY + 6 * d.HOUR_MS) != c(DAY + 6 * d.HOUR_MS)
    assert d.day_context([], DAY)(DAY) == (None, None)


def files(tmp_path, lines, name='2023-11-15_BTCUSDT_ob500.data'):
    (tmp_path / 'day.json').write_text(json.dumps({'schema': d.DAY_SCHEMA, 'symbol': 'BTCUSDT', 'day_ms': DAY}))
    (tmp_path / 'hourly.csv').write_text('')
    with zipfile.ZipFile(tmp_path / 'book.zip', 'w', zipfile.ZIP_DEFLATED) as z:
        z.writestr(name, '\n'.join(json.dumps(x) for x in lines) + '\n')


def line(kind, ts, bids, asks):
    return {'topic': 'orderbook.500.BTCUSDT', 'type': kind, 'ts': ts, 'data': {'s': 'BTCUSDT', 'b': bids, 'a': asks}}


def test_day_files(tmp_path):
    bids = [[str(100_000 - i), '0.1'] for i in range(60) if i != 10] + [['99990', '20']]
    lines = [line('snapshot', DAY, bids, [[str(100_001 + i), '0.1'] for i in range(60)])]
    lines += [line('delta', DAY + i * 1000, [], []) for i in range(1, 8)]
    lines += [line('delta', DAY + 7500, [[str(p), '0'] for p in range(99_991, 100_001)], [['99991', '1']])]
    files(tmp_path, lines)
    d.day_files(tmp_path)
    r = json.loads((tmp_path / 'result.json').read_text())
    rows = list(csv.reader(open(tmp_path / 'trades.csv', newline='')))
    assert r['schema'] == d.DAY_RESULT_SCHEMA and r['trades'] == len(rows) > 5 and r['trading_authorized'] is False
    assert (r['densities'], r['reached'], r['first_ms'], r['last_ms']) == (1, 1, DAY, DAY + 7500)
    assert all(len(x) == len(TRADE_COLUMNS) for x in rows)


@pytest.mark.parametrize('lines', [
    [], [line('delta', DAY, [], [])], [line('snapshot', DAY + 3 * d.DAY_MS, [], [])], [line('other', DAY, [], [])]])
def test_unusable_day_is_refused(tmp_path, lines):
    files(tmp_path, lines)
    with pytest.raises(JournalError):
        d.day_files(tmp_path)
    assert not (tmp_path / 'result.json').exists()


def test_damaged_or_foreign_zip_is_refused(tmp_path):
    files(tmp_path, [line('snapshot', DAY, [], [])], name='2023-11-15_ETHUSDT_ob500.data')
    with pytest.raises(JournalError):
        d.day_files(tmp_path)
    data = bytearray((tmp_path / 'book.zip').read_bytes())
    files(tmp_path, [line('snapshot', DAY, [['1', '1']], [['2', '1']])] * 50)
    data = bytearray((tmp_path / 'book.zip').read_bytes())
    data[80] ^= 0xFF
    (tmp_path / 'book.zip').write_bytes(bytes(data))
    with pytest.raises(JournalError):
        d.day_files(tmp_path)
