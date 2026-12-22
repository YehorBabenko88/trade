from math_backtest.engine.jobs import JobState
from math_backtest.market_store import Candle, MemoryMarketStore
from math_backtest.persistence.result_store import ResultStore
from math_backtest.service import (GridBacktestExecutor, build_worker, default_registry, enqueue,
                                   open_state, results_path)


def test_worker_runs_queued_backtest_on_grid_history_and_stores_result(tmp_path):
    loads = []

    def load(symbol, start_ms, end_ms):
        loads.append((symbol, start_ms, end_ms))
        return MemoryMarketStore().add_candles(
            Candle(symbol, '1m', i * 60_000, 100 + i, 101 + i, 99 + i, 100.5 + i, 1, 100) for i in range(30))

    state = open_state(tmp_path, kind='sqlite')
    job = enqueue(state, 'BTCUSDT', 'legacy_grid', '1.0')
    executor = GridBacktestExecutor('unused', default_registry(), results_path(tmp_path),
                                    load=load, now_ms=lambda: 29 * 60_000)
    worker = build_worker(tmp_path, 'unused', state=state, executor=executor)
    worker.snapshot_provider = lambda: __import__('math_backtest.engine.resource_manager', fromlist=['x']).ResourceSnapshot(
        64 * 2**30, 32 * 2**30, 500 * 2**30, 1.0, 8)
    assert worker.run_once() == 1
    assert state.get_job(job.id).state is JobState.COMPLETE
    assert loads == [('BTCUSDT', 0, 29 * 60_000)]
    store = ResultStore.open(results_path(tmp_path))
    try:
        latest = store.latest('BTCUSDT', 'legacy_grid')
    finally:
        store.close()
    assert latest['run_id'] == job.id and latest['metrics']['output']['candles_processed'] == 30
    worker.close()


def test_unknown_strategy_fails_job(tmp_path):
    state = open_state(tmp_path, kind='sqlite')
    job = enqueue(state, 'BTCUSDT', 'nope', '1')
    executor = GridBacktestExecutor('unused', default_registry(), results_path(tmp_path),
                                    load=lambda *a: MemoryMarketStore(), now_ms=lambda: 0)
    worker = build_worker(tmp_path, 'unused', state=state, executor=executor)
    worker.max_attempts = 1
    worker.snapshot_provider = lambda: __import__('math_backtest.engine.resource_manager', fromlist=['x']).ResourceSnapshot(
        64 * 2**30, 32 * 2**30, 500 * 2**30, 1.0, 8)
    worker.run_once()
    assert state.get_job(job.id).state is JobState.FAILED
    worker.close()
