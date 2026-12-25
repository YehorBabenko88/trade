import csv
import json
import math
import random

import pytest

from math_backtest import journal
from math_backtest.strategies.builtin.legacy_grid import MinuteCandle, run_legacy_suite

T0 = 1_700_000_040_000 - 1_700_000_040_000 % 60_000


def test_closed_candle_patterns_wait_until_close_and_require_adjacent_candles():
    hour = journal.HOUR_MS
    rows = [(0, 10, 11, 8, 9), (hour, 9, 12, 8, 11),
            (3 * hour, 11, 12, 8, 9), (4 * hour, 10, 12, 8, 10.1),
            (5 * hour, 11, 12, 8, 11.6)]
    assert journal.closed_candle_patterns(rows) == {
        2 * hour: ['bullish_engulfing'], 5 * hour: ['doji'], 6 * hour: ['hammer'],
    }


def walk(n, seed=7):
    rng, price, out = random.Random(seed), 30_000.0, []
    for i in range(n):
        o = price
        c = o * math.exp(rng.gauss(0, 0.0012))
        out.append([T0 + i * 60_000, o, max(o, c) * (1 + abs(rng.gauss(0, 0.0004))),
                    min(o, c) * (1 - abs(rng.gauss(0, 0.0004))), c])
        price = c if rng.random() > 0.01 else c * math.exp(rng.gauss(0, 0.012))  # opening gaps
    return out


def steps(rows, sizes):
    state, closed, i, result = None, [], 0, None
    while i < len(rows):
        n = sizes[len(closed) % len(sizes)]
        result = journal.run_step({'schema': journal.STEP_SCHEMA, 'symbol': 'BTCUSDT',
                                   'candles': rows[i:i + n], 'state': state})
        result = json.loads(json.dumps(result))  # state must survive storage
        state = result['state']
        closed += result['closed']
        i += n
    return closed, result


def key(t):
    return t['variant'], t['entry_time'], t['level_id']


def test_steps_give_the_trades_of_one_uninterrupted_run():
    rows = walk(9_000)
    whole = run_legacy_suite(MinuteCandle(*r) for r in rows)
    expected = {(n, t['entry_time'], t['level_id']): t for n, v in whole.items() for t in v['trades']}
    closed, last = steps(rows, [701, 1, 59, 1440])
    got = {key(t): t for t in closed}
    assert len(got) == len(closed)
    finished = {k: t for k, t in expected.items() if t['exit_reason'] != 'END_OF_DATA'}
    assert len(finished) > 500 and set(got) == set(finished)
    for k, t in finished.items():
        assert {f: got[k][f] for f in ('timeframe', 'level_type', 'direction', 'entry_price', 'take_profit',
                                      'stop_loss', 'exit_time', 'exit_price', 'exit_reason', 'gross_pnl',
                                      'net_pnl', 'fees')} == {f: t[f] for f in got[k] if f in t and f not in
                                                              ('level_id', 'entry_time', 'symbol')}
    assert {key(t) for t in last['open']} == {k for k, t in expected.items() if t['exit_reason'] == 'END_OF_DATA'}


def test_entry_context_uses_closed_hours_only():
    rows = walk(26 * 60 + 30)
    a = journal._Context(); b = journal._Context()
    changed = [r[:] for r in rows]
    boundary = rows[-1][0] - rows[-1][0] % 3_600_000
    for r in changed:
        if r[0] >= boundary:
            r[4] = r[4] * 2
    for x, y in zip(rows, changed):
        a.push(MinuteCandle(*x)); b.push(MinuteCandle(*y))
    assert a.at(rows[-1][0])[0] is not None and a.at(rows[-1][0]) == b.at(rows[-1][0])


def test_step_refuses_gaps_and_foreign_state():
    rows = walk(10)
    with pytest.raises(journal.JournalError):
        journal.run_step({'schema': journal.STEP_SCHEMA, 'symbol': 'X', 'candles': rows[:3] + rows[4:]})
    state = journal.run_step({'schema': journal.STEP_SCHEMA, 'symbol': 'X', 'candles': rows[:5]})['state']
    for symbol, candles in (('X', rows[6:]), ('Y', rows[5:])):
        with pytest.raises(journal.JournalError):
            journal.run_step({'schema': journal.STEP_SCHEMA, 'symbol': symbol, 'candles': candles, 'state': state})


def trades(edge_hours, edge, seed, weeks=200):
    rng, out = random.Random(seed), []
    for i in range(weeks * 7 * 24):
        t = T0 - T0 % 3_600_000 + i * 3_600_000
        good = (t // 3_600_000) % 24 in edge_hours
        net = rng.gauss(edge if good else -0.12, 1.0)
        out.append(('V', '1H', 'LONG', t, t + 60_000, net, net + .11, 100.0, rng.random(), rng.gauss(0, 1)))
    return out


def patterns(rows, **extra):
    return journal.find_patterns({'schema': journal.PATTERNS_SCHEMA, **extra}, lambda: iter(rows))


def test_patterns_find_a_real_edge_and_reject_noise():
    r = patterns(trades(range(8, 12), 0.3, 1))
    confirmed = [p['conditions'] for p in r['patterns'] if p['confirmed']]
    assert confirmed and all(c.get('hour_utc') == '08-12' for c in confirmed)
    assert r['trading_authorized'] is False
    for seed in range(2, 8):
        assert patterns(trades((), 0, seed))['confirmed'] == 0


def test_edge_that_stopped_working_is_not_confirmed():
    rows = trades(range(8, 12), 0.3, 1)
    split = patterns(rows)['split_time']
    rows = [r if r[3] < split else (*r[:5], -abs(r[5]), *r[6:]) for r in rows]
    r = patterns(rows)
    assert r['discovered'] > 0 and r['confirmed'] == 0


def test_hourly_context_becomes_a_condition():
    rows = trades((), 0, 3)
    funding = [[r[3], 1.0 if i % 3 == 0 else -float(i % 3)] for i, r in enumerate(rows)]
    rows = [(*r[:5], r[5] + (.6 if f[1] == 1.0 else 0), *r[6:]) for r, f in zip(rows, funding)]
    r = patterns(rows, hourly={'funding_rate': funding})
    assert any(p['confirmed'] and 'funding_rate' in p['conditions'] for p in r['patterns'])
    with pytest.raises(journal.JournalError):
        patterns(rows, hourly={'price_tomorrow': funding})


def test_funding_at_its_base_rate_most_of_the_time_still_splits():
    rows = trades((), 0, 3)
    funding = [[r[3], .0003 if i % 5 == 0 else -.0002 if i % 5 == 1 else .0001] for i, r in enumerate(rows)]
    rows = [(*r[:5], r[5] + (.8 if f[1] == .0003 else 0), *r[6:]) for r, f in zip(rows, funding)]
    r = patterns(rows, hourly={'funding_rate': funding})
    assert r['cuts']['funding_rate'] == [.0001, .0001]
    good = [p['conditions'].get('funding_rate') for p in r['patterns'] if p['confirmed']]
    assert 'high' in good and not {'low', 'mid'} & set(good)


def test_command_line_files(tmp_path):
    from math_backtest.__main__ import main
    rows = walk(4_000)
    closed, _ = steps(rows, [4_000])
    got = []
    for part in (rows[:2_500], rows[2_500:]):
        (tmp_path / 'step.json').write_text(json.dumps({'schema': journal.STEP_SCHEMA, 'symbol': 'BTCUSDT'}))
        (tmp_path / 'candles.csv').write_text(''.join(','.join(map(repr, r)) + '\n' for r in part))
        assert main(['journal-step', '--dir', str(tmp_path)]) == 0
        (tmp_path / 'state.out').replace(tmp_path / 'state.in')
        got += [r for r in csv.reader(open(tmp_path / 'trades.csv', newline='')) if r[12]]
    assert len(got) == len(closed) and {(r[0], int(r[7]), int(r[1])) for r in got} == {key(t) for t in closed}
    (tmp_path / 'candles.csv').write_text('')
    assert main(['journal-step', '--dir', str(tmp_path)]) == 2
    assert main(['journal-patterns', '--dir', str(tmp_path / 'absent')]) == 2
