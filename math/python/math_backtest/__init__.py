"""Strategy backtesting and research (formerly Strattester, then Grid ``grid/backtest``).

Relocated to Math by owner decisions D3/D7 (see
docs/backtest-relocation-20261213/README.md). History is supplied as
``math.backtest.market-history.v1`` records (``market_store``); jobs run in
``service``; job state is SQLite (stdlib) or PostgreSQL (optional extra
``backtest-postgres``, table ``math_backtest_jobs``).
"""
