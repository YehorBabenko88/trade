# Backtest relocation from Grid to Math (2026-12-13)

Owner decisions D3/D7: backtest and research compute belongs to Math, and the
`strattester_jobs` table goes with it. This change copies Grid's backtest
subsystem into Math. Grid main is **not** changed.

Source: `bybit-cluster-grid` `origin/main` at
`85697845d4bd634d3b6c99ef0036390d19f0cf85`. `provenance.json` maps every
target file to its Grid path and git blob sha, with one of these statuses:
`byte_identical`, `identical_except_import_rewrite` (`grid.backtest` ->
`math_backtest`), `modified` (with a note), or `new`.

## What moved

| Grid | Math |
| --- | --- |
| `grid/backtest/**` (87 files) | `python/math_backtest/**` (87 files, plus the new `persistence/legacy_jobs.py`) |
| `tests/**backtest**` (83 files) | `tests/backtest/**` (83 files, plus 3 new test modules) |
| `docs/backtest-strategy-development.md` | `docs/backtest-strategy-development.md` (byte-identical) |

The subpackages are unchanged: `engine/`, `persistence/`, `research/`,
`runtime/`, `strategies/`, `strategies/builtin/`. The package is in the wheel
(`pyproject.toml` `packages`).

## Grid-internal dependencies replaced

No Grid code was imported (`grid.*` other than `grid.backtest`, or
`market_data.*`). The coupling was at the database level, so these pieces
were replaced:

1. **`market_store.load_from_grid(con, …)`**. This read Grid's own tables
   (`ohlcv_1m`, `candles_1m`, `derivatives_metrics`) through asyncpg. It is
   replaced by `market_store.load_market_history(history, …)`, which takes
   one typed `math.backtest.market-history.v1` document:
   - `symbol`, `start_ms`, `end_ms`;
   - `candles_1m`, `trade_aggregates_1m` and `derivatives` as plain records.

   Each row is converted exactly as `load_from_grid` converted it. A document
   is refused as a whole, with a `MarketHistoryError.code`, if it has:
   - an unknown schema or field;
   - a row outside its window;
   - an off-grid minute or a duplicate time;
   - a non-finite number or a bool used as a number;
   - more than `MAX_ROWS` rows.
2. **`service.GridBacktestExecutor(dsn, …)`**. This loaded history from
   Grid's PostgreSQL. It is replaced by `BacktestExecutor(history_dir, …)`,
   which reads `<history_dir>/<SYMBOL>.json` market-history documents or takes
   any `load(symbol, start_ms, end_ms)` callable. `GridBacktestExecutor` is
   kept as an alias.
3. **`research.runner.ResearchRunner(con=None, *, load=None)`**. Its default
   Grid-PostgreSQL loader is removed, and `load` is now required.
4. **Environment variables**: `GRID_BACKTEST_ROOT`, `GRID_BACKTEST_STATE`,
   `GRID_NODE_ID` and `POSTGRES_DSN` are renamed to `MATH_BACKTEST_ROOT`,
   `MATH_BACKTEST_STATE`, `MATH_BACKTEST_NODE_ID` and
   `MATH_BACKTEST_POSTGRES_DSN`. `MATH_BACKTEST_HISTORY_DIR` is new. The CLI is
   `python -m math_backtest`.

## Overlap with code already in Math (reused, not duplicated)

- `strategies/base.py` and `strategies/registry.py` now re-export
  `math_paper.contracts`: `DataRequirement`, `StrategyDefinition`,
  `Strategy`, `strategy_fingerprint` and `StrategyRegistry`. Both had been
  ported earlier from the same Strattester files. Math's versions are
  stricter:
  - datasets are normalized to plain names, and `DatasetKind` input is
    accepted;
  - the fingerprint uses the `math.paper.implementation.v1` encoding, so
    **result fingerprints differ from the ones Grid stored** for the same
    strategy.
- `engine/executor.StrategyResult` is now
  `math_paper.research_execution.StrategyResult`. The two dataclasses are
  identical.
- These were **not consolidated** (open owner item):
  - `engine/executor.execute_strategy`, a store-based runner with the
    pre-hardening readiness rules, still lives next to
    `math_paper.research_execution.execute_frozen_strategy`. That is the
    hardened frozen-snapshot runner, with permits, closed windows and
    `validate_range`. Moving the backtest service onto it changes behaviour
    (a store must provide `research_snapshot_active` and `validate_range`),
    and Grid's executor tests encode the current rules.
  - Several `research/*` modules sit in the same domain as `math_paper`
    modules but have different APIs and semantics, for example
    `volatility`/`VolatilityObservatory` against
    `math_paper.volatility.VolatilityAnalyzer`, `smc` against
    `market_structure`, `execution` against `scale_execution`/`paper`, and
    `resampling` against `history_statistics`. They were moved unchanged.

## PostgreSQL job state

- **Table rename.** `strattester_jobs` is now `math_backtest_jobs`.
- **Other tables are not renamed.** `strattester_nodes`,
  `strattester_membership`, `strattester_brain_lease`,
  `strattester_learning_events` and `strattester_learning_log` keep their
  names. D7 names only the jobs table, and the ported tests pin the other
  names.
- **Legacy copy helper.** `math_backtest.persistence.legacy_jobs.migrate_legacy_jobs(con)`
  (also `PostgresStateStore.migrate_legacy_jobs()`) does a one-way copy:
  - it only reads the legacy `strattester_jobs` table (`to_regclass`,
    `SELECT`) and never writes to it, drops it or renames it;
  - it inserts with `ON CONFLICT (id) DO NOTHING`, so it is idempotent and
    never overwrites a Math row;
  - it returns a receipt with legacy row count, copied, already present and
    conflicting ids.

  Nothing runs it automatically.
- **Optional dependencies.** `psycopg` is in the optional extra
  `backtest-postgres`, and `psutil` (worker host sampling, now imported
  lazily) is in `backtest-worker`. SQLite state uses only the standard
  library. `asyncpg` is no longer used.
- **Tests.** The PostgreSQL tests skip unless
  `MATH_BACKTEST_TEST_POSTGRES_DSN` is set.

## Tests not ported verbatim

From Grid `tests/backtest/research/test_runner.py`, two tests drove the
removed Grid-table SQL loader through a fake Grid database:
`test_runner_loads_window_from_grid_and_runs` and
`test_runner_starts_at_instrument_launch_and_rejects_empty_window`. Both are
re-expressed over market-history records in
`tests/backtest/test_market_history.py`, with the same expected outputs. The
SQL table-order assertion (`db.queries`) has no equivalent. Every other test
is ported with only its imports rewritten.

## Grid-side follow-up (not done here)

- Grid should later remove `grid/backtest/` and its tests, and depend on
  Math's `math_backtest` through the versioned API.
- Grid should produce `math.backtest.market-history.v1` documents from its
  history tables. That is the Grid side of the new input boundary.
- Grid's `/market/v1/research` reads `research_results.sqlite3` from
  `GRID_BACKTEST_ROOT`. It will need to point at Math's result store, or at a
  versioned result export.
