from datetime import datetime, timedelta, timezone

from grid.simulation_learning import journal_sample, research_sample


def test_closed_losses_and_wins_use_only_entry_features():
    t = datetime(2025, 1, 1, tzinfo=timezone.utc)
    cutoff = datetime(2026, 1, 1, tzinfo=timezone.utc)
    row = dict(symbol='BTCUSDT', direction='long', entry_ts=t, exit_ts=t+timedelta(hours=1),
               entry_price=100, notional=100, net_pnl=-2, exit_reason='TIME', level_price=99,
               exit_price=98, vol_24h=.01)
    sample = journal_sample(row, cutoff)
    assert sample['target']['simulated_net_return_bps'] == -200
    assert 'exit_price' not in sample['features'] and 'net_pnl' not in sample['features']
    assert sample['feature_ts'] <= sample['event_ts'] <= sample['label_end_ts']
    row['net_pnl'] = 2
    assert journal_sample(row, cutoff)['target']['simulated_net_return_bps'] == 200
    for changed in ({'exit_ts':None}, {'net_pnl':float('nan')}, {'notional':0},
                    {'exit_ts':cutoff}, {'exit_reason':'END'}):
        assert journal_sample(dict(row, **changed), cutoff) is None


def test_a_loser_that_never_closed_teaches_its_loss_at_the_horizon():
    t = datetime(2024, 1, 1, tzinfo=timezone.utc)
    cutoff = datetime(2026, 1, 1, tzinfo=timezone.utc)
    row = dict(symbol='BTCUSDT', direction='LONG', entry_ts=t, exit_ts=cutoff+timedelta(days=300), entry_price=100, notional=100,
               gross_pnl=5, net_pnl=4, exit_reason='END', horizon_close=80)
    sample = journal_sample(row, cutoff)
    assert -2004 < sample['target']['simulated_net_return_bps'] < -2002              # -20 % and a month's share of the costs
    assert sample['label_end_ts'] == t+timedelta(days=30)
    assert journal_sample(dict(row, horizon_close=None), cutoff) is None
    assert journal_sample(dict(row, entry_ts=cutoff-timedelta(days=9)), cutoff) is None


def test_the_exit_level_of_a_grid_order_is_no_input():
    t = datetime(2024, 1, 1, tzinfo=timezone.utc)
    row = dict(strategy_id='grid_baskets', symbol='BTCUSDT', direction='LONG', entry_ts=t, exit_ts=t+timedelta(hours=1), entry_price=100,
               notional=100, net_pnl=-5, exit_reason='SL', stop_loss=95, take_profit=None, level_price=101)
    f = journal_sample(row, datetime(2026, 1, 1, tzinfo=timezone.utc))['features']
    assert 'stop_loss_distance_bps' not in f and 'level_price_distance_bps' in f
    assert 'stop_loss_distance_bps' in journal_sample(dict(row, strategy_id='other'), datetime(2026, 1, 1, tzinfo=timezone.utc))['features']


def test_research_rejects_features_from_after_entry_and_sealed_outcomes():
    cutoff = datetime(2026, 1, 1, tzinfo=timezone.utc)
    t = int(datetime(2025,1,1,tzinfo=timezone.utc).timestamp()*1000)
    trade = dict(symbol='BTCUSDT',side='short',signal_t=t,entry_t=t,exit_t=t+60_000,
                 entry_price=100,entry_notional=100,net_pnl=-1)
    assert research_sample(trade, cutoff)
    assert research_sample(dict(trade, signal_t=t+1), cutoff) is None
    assert research_sample(dict(trade, exit_t=int(cutoff.timestamp()*1000)), cutoff) is None


def test_journal_directions_distances_and_entry_indicators():
    import json
    t = datetime(2025, 1, 1, tzinfo=timezone.utc)
    row = dict(symbol='BTCUSDT', direction='SHORT', entry_ts=t, exit_ts=t+timedelta(hours=1), entry_price=100, notional=100,
               net_pnl=-2, exit_reason='SL', level_price=101, take_profit=98, stop_loss=101,
               known=json.dumps({'delta_15m': .2, 'imbalance': None}))
    f = journal_sample(row, datetime(2026, 1, 1, tzinfo=timezone.utc))['features']
    assert f['direction'] == -1 and f['entry:delta_15m'] == .2 and 'entry:imbalance' not in f
    assert round(f['take_profit_distance_bps']) == -200 and round(f['stop_loss_distance_bps']) == 100
    assert not {'entry_price', 'level_price', 'take_profit', 'stop_loss'} & set(f)


def test_a_mark_changes_only_when_earlier_trades_may_have_changed():
    from grid.simulation_learning import journal_mark
    cut = datetime(2026, 1, 1, tzinfo=timezone.utc)
    row = dict(first_ts=cut-timedelta(days=900), through=cut+timedelta(days=5), updated_at=cut+timedelta(days=5))
    later = dict(row, through=cut+timedelta(days=6), updated_at=cut+timedelta(days=6))
    assert journal_mark(row, cut, True) == journal_mark(later, cut, True)          # a walked journal only appends
    assert journal_mark(row, cut, False) != journal_mark(later, cut, False)        # a published one was published again
    early = dict(row, through=cut-timedelta(days=9))
    assert journal_mark(early, cut, True, cut) != journal_mark(early, cut, True, cut+timedelta(days=8))
