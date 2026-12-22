"""Compatibility name for consumers of Math main's ``market_profile_math``.

Math main shipped these pure Decimal market kernels as ``market_profile_math``
(imported by Grid ``grid/market_api.py`` and the Terminan companion). On this
line the single implementation is ``market_math``; this module only re-exports
it so existing imports keep working. No code lives here: never add a second
implementation, change ``market_math`` instead.

Every public name of main's module is re-exported. Keyword-only extensions of
``market_math`` (``price_bucket(rounding=)``, ``volume_profile_poc(tie_policy=)``,
``flow_window_metrics/wall_turnover_ratios(ratio_precision=)``) default to
main's behaviour. ``market_math`` additionally bounds exact accumulated
Decimal amounts (``MARKET_DECIMAL_DOMAIN``), so extreme magnitudes that main
accepted may be refused, and so are some malformed events main skipped (e.g. a
negative ``flow_window_metrics`` timestamp). ``aggregate_orderflow`` price-mode
bucket keys are value-equal to main's but carry the tick's exponent
(``Decimal("84.60")`` where main gave ``Decimal("84.6")``).
"""
from collections.abc import Mapping  # noqa: F401  (public name of main's module)
from decimal import Context, Decimal, Inexact, MAX_EMAX, MIN_EMIN, ROUND_FLOOR  # noqa: F401
from math import isfinite  # noqa: F401

from market_math import (  # noqa: F401
    MAX_ORDERFLOW_BATCH,
    MAX_STREAM_BUCKETS,
    MAX_STREAM_EVENTS,
    aggregate_orderflow,
    aggregate_orderflow_stream,
    executed_volume_delta,
    flow_window_metrics,
    large_liquidity_levels,
    orderflow_volume_metrics,
    price_bucket,
    tape_velocity_metrics,
    untouched_decimal_levels,
    untouched_timeframe_levels,
    volume_profile_poc,
    wall_notional,
    wall_turnover_ratios,
)

__all__ = [
    'MAX_ORDERFLOW_BATCH', 'MAX_STREAM_BUCKETS', 'MAX_STREAM_EVENTS', 'aggregate_orderflow',
    'aggregate_orderflow_stream', 'executed_volume_delta', 'flow_window_metrics',
    'large_liquidity_levels', 'orderflow_volume_metrics', 'price_bucket', 'tape_velocity_metrics',
    'untouched_decimal_levels', 'untouched_timeframe_levels', 'volume_profile_poc', 'wall_notional',
    'wall_turnover_ratios',
]
