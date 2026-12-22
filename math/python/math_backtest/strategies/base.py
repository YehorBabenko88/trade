"""Strategy contracts for backtests: reuses Math's single strategy contract.

Relocated from Grid ``grid/backtest/strategies/base.py``. That module defined
its own ``DataRequirement``/``StrategyDefinition``/``strategy_fingerprint``,
which duplicated ``math_paper.contracts`` (already ported to Math from
Strattester ``strattester/strategies/base.py``). Math keeps one implementation:
the names below are the ``math_paper.contracts`` objects.

Differences versus the Grid copy (all stricter, none relaxing):

* ``DataRequirement.dataset`` is normalized to the plain dataset name
  (``'candles'``) instead of ``DatasetKind``; ``DatasetKind`` members are
  accepted on input. Unknown datasets, empty timeframes and non-bool
  ``required`` are refused.
* ``strategy_fingerprint`` is ``math.paper.implementation.v1`` (canonical
  evidence encoding) and refuses implementations whose source is unavailable;
  fingerprints therefore differ from those Grid stored for the same strategy.
"""
from __future__ import annotations

import inspect  # noqa: F401  (tests patch ``base.inspect.getsource``)

from math_paper.contracts import (DataRequirement, Strategy, StrategyDefinition,
                                  strategy_fingerprint, strategy_identity)
from math_backtest.datasets import DatasetKind

__all__ = ['DataRequirement', 'DatasetKind', 'Strategy', 'StrategyDefinition',
           'strategy_fingerprint', 'strategy_identity']
