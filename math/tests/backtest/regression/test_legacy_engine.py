from math_backtest.strategies.builtin.legacy_grid import BacktestConfig,BacktestEngine,LevelSeed,MinuteCandle

def C(t,o,h,l,c): return MinuteCandle(t,o,h,l,c,1,1)

def test_high_level_strict_break_and_tp():
    e=BacktestEngine('X',BacktestConfig(taker_fee=0))
    e.add_level(LevelSeed('1H','HIGH',100,0,0))
    e.process_minute(C(60_000,99,99.6,98.9,99.5))
    assert len(e.open_positions)==1
    e.process_minute(C(120_000,99.5,100.0,99.2,99.8))
    assert not next(iter(e.levels.values())).broken
    e.process_minute(C(180_000,99.8,101.1,99.7,100.8))
    assert next(iter(e.levels.values())).broken
    assert e.closed_trades[0].exit_reason=='TP'

def test_stop_rearms_unbroken_level():
    e=BacktestEngine('X',BacktestConfig(taker_fee=0))
    e.add_level(LevelSeed('1H','HIGH',100,0,0))
    e.process_minute(C(60_000,99,99.6,98.9,99.5))
    e.process_minute(C(120_000,99.4,99.6,98.0,98.4))
    assert e.closed_trades[-1].exit_reason=='SL'
    e.process_minute(C(180_000,98.4,99.6,98.2,99.5))
    assert len(e.open_positions)==0
    assert e.closed_trades[-1].exit_reason=='SL'

def test_intrabar_entry_uses_conservative_same_minute_stop():
    e=BacktestEngine('X',BacktestConfig(taker_fee=0))
    e.add_level(LevelSeed('1H','HIGH',100,0,0))
    e.process_minute(C(60_000,99.0,101.0,97.0,99.0))
    assert len(e.open_positions)==0
    assert len(e.closed_trades)==1
    assert e.closed_trades[-1].exit_reason=='SL'

def test_gap_stop_uses_worse_open_fill():
    e=BacktestEngine('X',BacktestConfig(taker_fee=0))
    e.add_level(LevelSeed('1H','HIGH',100,0,0))
    e.process_minute(C(60_000,99.5,99.6,99.4,99.5))
    trade=next(iter(e.open_positions.values()))
    e.process_minute(C(120_000,98.0,99.0,97.8,98.5))
    assert e.closed_trades[0].exit_reason=='SL'
    assert e.closed_trades[0].exit_price==98.0
    assert e.closed_trades[0].exit_price<trade.stop_loss

def test_reversal_high_can_open_short():
    e=BacktestEngine('X',BacktestConfig(allowed_level_types=('HIGH',),high_direction='SHORT',taker_fee=0))
    e.add_level(LevelSeed('1H','HIGH',100,0,0))
    e.process_minute(C(60_000,99.0,99.6,98.9,99.5))
    assert next(iter(e.open_positions.values())).direction=='SHORT'

def test_intrabar_entry_takes_no_same_bar_take_profit():
    # HIGH_SHORT: trigger 99.5, short TP 98.0075. The bar's low 97.9 may come
    # before the intrabar fill at 99.5, so a same-bar TP would be look-ahead.
    e=BacktestEngine('X',BacktestConfig(allowed_level_types=('HIGH',),high_direction='SHORT',taker_fee=0))
    e.add_level(LevelSeed('1H','HIGH',100,0,0))
    e.process_minute(C(60_000,99.0,99.6,97.9,99.4))
    trade=next(iter(e.open_positions.values()))
    assert trade.entry_was_intrabar and trade.entry_price==99.5 and e.closed_trades==[]
    # TP becomes reachable from the next bar on.
    e.process_minute(C(120_000,99.4,99.45,97.9,98.2))
    assert [(t.exit_reason,t.exit_price) for t in e.closed_trades]==[('TP',trade.take_profit)]

def test_intrabar_long_entry_tp_waits_for_next_bar():
    e=BacktestEngine('X',BacktestConfig(taker_fee=0))
    e.add_level(LevelSeed('1H','HIGH',100,0,0))
    # trigger 99.5 crossed intrabar; TP 100.9925 is not admissible in this bar
    # (and the level breaks at 100.1 anyway, which never closes an open trade).
    e.process_minute(C(60_000,99.0,99.9,98.9,99.7))
    assert len(e.open_positions)==1 and e.closed_trades==[]
    e.process_minute(C(120_000,99.7,101.5,99.6,101.0))
    assert e.closed_trades[-1].exit_reason=='TP'

def test_open_entry_still_checks_same_bar_take_profit():
    # Entry at the bar open (not intrabar): the whole bar follows the fill.
    e=BacktestEngine('X',BacktestConfig(allowed_level_types=('HIGH',),high_direction='SHORT',taker_fee=0))
    e.add_level(LevelSeed('1H','HIGH',100,0,0))
    e.process_minute(C(60_000,99.6,99.7,97.0,97.5))
    assert [(t.entry_was_intrabar,t.exit_reason) for t in e.closed_trades]==[(False,'TP')]
