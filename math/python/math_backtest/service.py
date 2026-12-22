"""Backtest service: the backtest job worker running on supplied market history.

Relocated from Grid ``grid/backtest/service.py`` (owner decisions D3/D7:
backtest compute belongs to Math). Jobs (``engine.jobs.Job`` with
``job_type='backtest'``, ``symbol``, ``strategy_id``, ``strategy_version``)
are queued in the state store. The worker claims them under a lease, loads the
symbol's history, runs the strategy and stores the result in the result store.

Boundary change versus Grid: Grid's executor read history straight from Grid's
PostgreSQL tables. Math never reads another module's tables, so history comes
in as ``math.backtest.market-history.v1`` documents (see
``market_store.load_market_history``): by default one JSON file per symbol in
``MATH_BACKTEST_HISTORY_DIR`` (``<root>/history/<SYMBOL>.json``), or any
``load(symbol, start_ms, end_ms)`` callable returning a market store.

Configuration (environment):

- ``MATH_BACKTEST_ROOT``: directory for the SQLite job state, the result store
  (``results/research_results.sqlite3``), history files and logs.
  Default ``./backtest``.
- ``MATH_BACKTEST_STATE``: ``sqlite`` (default) or ``postgres``.
- ``MATH_BACKTEST_POSTGRES_DSN``: job-state database when the state is
  ``postgres`` (needs the ``backtest-postgres`` extra).
- ``MATH_BACKTEST_HISTORY_DIR``: market-history documents (default
  ``<root>/history``).
- ``MATH_BACKTEST_NODE_ID``: this node's id for job placement and fencing.

Run: ``python -m math_backtest worker`` or enqueue with
``python -m math_backtest enqueue SYMBOL STRATEGY_ID VERSION``.
Single jobs scheduled by Grid (``math.backtest.job.v1``) do not use this
worker: ``python -m math_backtest run-job`` (see ``math_backtest.contract``).
"""
from __future__ import annotations

import json
import os
from pathlib import Path

from .engine.executor import execute_strategy
from .engine.jobs import Job, JobState
from .engine.scheduler import Scheduler
from .market_store import load_market_history
from .persistence.result_store import ResultStore
from .persistence.sqlite_state_store import SQLiteStateStore
from .runtime.lifecycle import Lifecycle
from .runtime.logging import build_logger
from .runtime.system_resources import snapshot
from .runtime.worker import WorkerRuntime
# ``default_registry`` moved to ``strategies.registry``; re-exported here for callers.
from .strategies.registry import default_registry  # noqa: F401


def results_path(root):
    return Path(root) / "results" / "research_results.sqlite3"


def history_file(history_dir, symbol):
    if not isinstance(symbol, str) or not symbol.isalnum():
        raise ValueError(f"invalid symbol {symbol!r}")
    return Path(history_dir) / f"{symbol}.json"


class BacktestExecutor:
    """Runs one backtest job on supplied market history (called in worker threads).

    ``history_dir`` holds ``<SYMBOL>.json`` market-history documents used when
    no ``load`` callable is given. (Grid's ``GridBacktestExecutor`` took a
    PostgreSQL DSN of Grid's database in this position.)
    """

    def __init__(self, history_dir, registry, results, *, load=None, now_ms=None):
        self.history_dir = history_dir
        self.registry = registry
        self.results = Path(results)
        self.load = load or self._load
        self.now_ms = now_ms

    def _load(self, symbol, start_ms, end_ms):
        with open(history_file(self.history_dir, symbol), encoding="utf-8") as handle:
            history = json.load(handle)
        if history.get("symbol") != symbol:
            raise ValueError(f"history file does not belong to {symbol}")
        return load_market_history(history, start_ms=start_ms, end_ms=end_ms)

    def definition(self, job):
        for item in self.registry.discover():
            if item.id == job.strategy_id and item.version == job.strategy_version and item.enabled:
                return item
        raise LookupError(f"strategy {job.strategy_id}@{job.strategy_version} not registered")

    def __call__(self, job):
        import time
        definition = self.definition(job)
        end_ms = self.now_ms() if self.now_ms else int(time.time() * 1000) // 60_000 * 60_000 - 60_000
        store = self.load(job.symbol, 0, end_ms)
        result = execute_strategy(definition, store, job.symbol)
        results = ResultStore.open(self.results)
        try:
            results.put(job.id, job.symbol, result.strategy_id, result.strategy_version,
                        {"fingerprint": result.fingerprint, "output": result.output})
        finally:
            results.close()
        return result


# Name kept for callers relocated from Grid (``grid.backtest.service``).
GridBacktestExecutor = BacktestExecutor


def open_state(root, dsn=None, kind=None):
    kind = kind or os.environ.get("MATH_BACKTEST_STATE", "sqlite")
    if kind == "postgres":
        from .persistence.postgres_state_store import PostgresStateStore
        return PostgresStateStore.connect(dsn or os.environ["MATH_BACKTEST_POSTGRES_DSN"])
    Path(root).mkdir(parents=True, exist_ok=True)
    return SQLiteStateStore.open(Path(root) / "state.sqlite3")


def build_worker(root, dsn, *, registry=None, state=None, node_id=None, executor=None, history_dir=None):
    """``dsn`` is the job-state database (only used when the state is ``postgres``)."""
    root = Path(root)
    state = state or open_state(root, dsn)
    history_dir = history_dir or os.environ.get("MATH_BACKTEST_HISTORY_DIR") or root / "history"
    executor = executor or BacktestExecutor(history_dir, registry or default_registry(), results_path(root))
    logger = build_logger(root / "logs" / "worker.jsonl", "math_backtest.worker")
    return WorkerRuntime(state, Scheduler(state), executor, Lifecycle(), logger,
                         lambda: snapshot(root), node_id=node_id, execution_mode="thread",
                         resources=[state])


def enqueue(state, symbol, strategy_id, strategy_version):
    job = Job.new("backtest", symbol=symbol, strategy_id=strategy_id,
                  strategy_version=strategy_version, state=JobState.READY)
    state.put_job(job)
    return job
