"""Strategy registry for backtests: Math's single registry (``math_paper.contracts``).

Relocated from Grid ``grid/backtest/strategies/registry.py``, which duplicated
``math_paper.contracts.StrategyRegistry`` (same register/discover/set_enabled
semantics; Math's additionally type-checks its inputs).

``default_registry`` (formerly defined in ``math_backtest.service``) lists the
strategies a backtest job may name. It lives here, next to the registry, so
the pure job contract (``math_backtest.contract``) can use it without importing
the worker service and its storage adapters.
"""
from math_paper.contracts import StrategyRegistry

__all__ = ['StrategyRegistry', 'default_registry']


def default_registry():
    from math_backtest.strategies.base import StrategyDefinition
    from math_backtest.strategies.builtin.legacy_grid import LegacyGridStrategy
    registry = StrategyRegistry()
    registry.register(StrategyDefinition(LegacyGridStrategy.id, LegacyGridStrategy.version,
                                         LegacyGridStrategy.requirements, LegacyGridStrategy))
    return registry
