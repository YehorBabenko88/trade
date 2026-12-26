import json

import pytest

from math_backtest import journal
from math_backtest.volatility_harvest import Grid, Spike, variants
from .test_journal import T0, key, walk

MIN = 60_000
CONTEXT = (.016, 0.0, 0.0)             # hourly volatility 1.6 %, no trend


def run(rows, sizes):
    state, closed, i, n = None, [], 0, 0
    while i < len(rows):
        size = sizes[n % len(sizes)]
        r = json.loads(json.dumps(journal.run_harvest_step({
            'schema': journal.STEP_SCHEMA, 'symbol': 'BTCUSDT', 'candles': rows[i:i + size], 'state': state})))
        state, i, n = r['state'], i + size, n + 1
        closed += r['closed']
    return closed, r


def grid(step=.25, n=3):
    g = Grid('GRID', ('grid', step, n, False))
    g.minute((T0, 1000.0, 1000.0, 1000.0, 1000.0), None, CONTEXT)      # anchor 1000, step 0.4 %
    return g


def test_steps_give_the_trades_of_one_uninterrupted_run():
    rows = walk(9_000)
    rows = [[r[0], *(1000 * (x / 1000) ** 4 for x in r[1:])] for r in rows]     # four times as volatile
    whole, end = run(rows, [len(rows)])
    parts, last = run(rows, [701, 1, 59, 1440])
    assert len(whole) > 100 and {t['variant'].split('_')[0] for t in whole} == {'GRID', 'SPIKE'}
    wins = [t for t in whole if t['exit_reason'] == 'TP']
    assert wins and all(t['net_pnl'] >= .01 * t['notional'] for t in wins)
    assert sorted(parts, key=key) == sorted(whole, key=key)
    assert sorted(last['open'], key=key) == sorted(end['open'], key=key)
    assert end['trading_authorized'] is False


def test_state_of_another_strategy_is_refused():
    rows = walk(30)
    state = journal.run_step({'schema': journal.STEP_SCHEMA, 'symbol': 'BTCUSDT', 'candles': rows, 'state': None})['state']
    with pytest.raises(journal.JournalError):
        journal.run_harvest_step({'schema': journal.STEP_SCHEMA, 'symbol': 'BTCUSDT', 'candles': rows, 'state': state})


def test_grid_order_needs_a_price_beyond_it_and_no_profit_in_the_same_minute():
    g = grid()
    g.minute((T0 + MIN, 1000, 1000, 996.0, 1000), 1000, CONTEXT)       # touched only
    assert not g.trades
    g.minute((T0 + 2 * MIN, 1000, 1003, 995.9, 1000.4), 1000, CONTEXT)
    assert list(g.trades) == [-1] and not g.closed                     # one step back would not pay
    g.minute((T0 + 3 * MIN, 1000, 1001, 999.5, 1000), 1000.4, CONTEXT)
    assert not g.closed
    target = g.trades[-1]['take_profit']
    g.minute((T0 + 4 * MIN, 1000, target + .1, 999.5, 1000), 1000, CONTEXT)
    t = next(t for t in g.closed if t['direction'] == 'LONG')
    assert (t['entry_price'], t['exit_price'], t['exit_reason']) == (pytest.approx(996), target, 'TP')
    assert t['net_pnl'] >= 1 and 1000 < target < 1016
    assert t['fees'] == pytest.approx(100 * .0002 * (1 + target / 996))
    assert t['net_pnl'] == pytest.approx(t['gross_pnl'] - t['fees'])


def test_an_order_is_not_placed_again_beyond_the_market():
    """After a take profit in a wide minute the order came back above a market that had fallen through it, and was
    "filled" at a price the next minute never traded."""
    g = grid()
    g.minute((T0 + MIN, 1000, 1000, 995.9, 999), 1000, CONTEXT)
    target = g.trades[-1]['take_profit']
    g.minute((T0 + 2 * MIN, 999, target + .1, 993, 993), 999, CONTEXT)     # profit, then a fall through the order at 996
    assert [t['exit_reason'] for t in g.closed if t['direction'] == 'LONG'] == ['TP']
    g.minute((T0 + 3 * MIN, 993, 994, 992.5, 994), 993, CONTEXT)
    assert -1 not in g.trades
    g.minute((T0 + 4 * MIN, 994, 997, 994, 997), 994, CONTEXT)             # back above: the order can rest again
    assert -1 not in g.trades
    g.minute((T0 + 5 * MIN, 997, 997, 995, 995), 997, CONTEXT)
    assert g.trades[-1]['entry_price'] == pytest.approx(996)


def test_leaving_the_grid_closes_everything_at_a_loss_or_worse_price():
    g = grid()
    g.minute((T0 + MIN, 1000, 1000, 990, 990), 1000, CONTEXT)          # fills -1 and -2
    g.minute((T0 + 2 * MIN, 980, 981, 979, 980), 990, CONTEXT)         # opens below the end of the grid
    assert [t['exit_reason'] for t in g.closed] == ['SL'] * 3
    assert {t['exit_price'] for t in g.closed} == {980 * .9998}        # a market exit slips
    assert not g.trades and g.anchor is None


def test_grid_ends_after_a_day_and_calm_grid_waits():
    g = grid()
    g.minute((T0 + MIN, 1000, 1000, 995.9, 996), 1000, CONTEXT)
    g.minute((T0 + 1440 * MIN, 999.5, 999.5, 999.5, 999.5), 996, CONTEXT)
    t, = g.closed
    assert (t['exit_reason'], t['exit_price']) == ('TIME', 999.5 * .9998)
    assert t['fees'] == pytest.approx(.02 + .055 * t['exit_price'] / 996 + 3 * .01)      # three settlements in a day
    assert g.anchor == 999.5                                           # a new grid starts at once
    calm = Grid('CALM', ('grid', .25, 3, True))
    calm.minute((T0, 1000, 1000, 1000, 1000), None, (.004, 0.0, .02))
    assert calm.anchor is None
    calm.minute((T0, 1000, 1000, 1000, 1000), None, (.016, 0.0, .001))
    assert calm.anchor == 1000


def test_a_grid_too_narrow_for_one_percent_does_not_start():
    g = Grid('GRID', ('grid', .25, 3, False))
    g.minute((T0, 1000.0, 1000.0, 1000.0, 1000.0), None, (.004, 0.0, 0.0))               # step 0.1 %
    assert g.anchor is None and not g.trades
    g.minute((T0 + MIN, 1000.0, 1000.0, 1000.0, 1000.0), 1000, (.0072, 0.0, 0.0))        # step 0.18 %
    assert sorted(g.targets) == [-3, 3]                                                  # only the far levels pay


def test_spike_waits_for_the_return_and_stops_first():
    def spike():
        s = Spike('SPIKE', ('spike', 1.0, .75, False))
        s.minute((T0, 1000, 1000, 983.5, 984), 1000, CONTEXT)          # bought at 984
        return s
    s = spike()
    assert s.trades[1]['entry_price'] == pytest.approx(984) and not s.closed
    s.minute((T0 + MIN, 984, 996.5, 984, 996), 984, CONTEXT)
    assert [(t['exit_reason'], t['exit_price']) for t in s.closed] == [('TP', pytest.approx(996))]
    assert s.closed[0]['net_pnl'] >= 1
    s = spike()
    s.minute((T0 + MIN, 984, 997, 967, 996), 984, CONTEXT)           # both reached: the stop counts
    assert [t['exit_reason'] for t in s.closed if t['direction'] == 'LONG'][0] == 'SL'
    s = spike()
    s.minute((T0 + 60 * MIN, 984.5, 984.6, 984.4, 984.5), 984.5, CONTEXT)
    assert [(t['exit_reason'], t['exit_price']) for t in s.closed] == [('TIME', 984.5 * .9998)]
    s = Spike('SPIKE', ('spike', 1.0, .5, False))                      # half of 1.6 % back does not pay
    s.minute((T0, 1000, 1000, 983.5, 984), 1000, CONTEXT)
    assert not s.trades


def test_step_files_choose_the_strategy(tmp_path):
    (tmp_path / 'candles.csv').write_text('\n'.join(','.join(map(repr, r)) for r in walk(1500)) + '\n')
    request = {'schema': journal.STEP_SCHEMA, 'symbol': 'BTCUSDT', 'strategy': 'volatility_harvest'}
    (tmp_path / 'step.json').write_text(json.dumps(request))
    journal.step_files(tmp_path)
    r = json.loads((tmp_path / 'result.json').read_text())
    assert (r['strategy_id'], r['minutes']) == ('volatility_harvest', 1500)
    assert len(variants()) == 18
    (tmp_path / 'step.json').write_text(json.dumps({**request, 'strategy': 'other'}))
    with pytest.raises(journal.JournalError):
        journal.step_files(tmp_path)
