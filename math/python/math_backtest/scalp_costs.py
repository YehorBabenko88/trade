"""Position-notional net return for fee-aware historical targets.

Thin compatibility layer: the formula lives in
``math_backtest.research.exit_policy`` (fees + spread/slippage on the TP fill
+ expected funding, docs/EXIT-POLICY.md). With the default zero slippage and
funding the results are the fee-only ones this module always gave.
"""
from .research.exit_policy import ExitCosts, meets_min_net, min_tp_price

MIN_NET_TARGET = .01


def target_price(entry, side, entry_fee, exit_fee, minimum=MIN_NET_TARGET, *, exit_adverse_bps=0.0,
                 funding_bps_per_8h=0.0, holding_ms=0, stop=None):
    """Least favourable target with net >= ``minimum`` of the entry notional.
    Fee-only: side*(exit/entry-1) - entry_fee - exit_fee*(exit/entry) = minimum."""
    costs = ExitCosts(float(entry_fee), float(exit_fee), 0.0, float(exit_adverse_bps), float(funding_bps_per_8h))
    return min_tp_price(side, entry, costs, minimum, holding_ms, stop)


def eligible_target(entry, target, side, entry_fee, exit_fee):
    boundary = target_price(entry, side, entry_fee, exit_fee)
    return target >= boundary if side > 0 else target <= boundary


def meets_net_target(entry, target, side, entry_fee, exit_fee, minimum, *, exit_adverse=0, funding=0):
    """Compare without division, including for Decimal execution prices."""
    return meets_min_net(side, entry, target, entry_fee, exit_fee, minimum, exit_adverse=exit_adverse,
                         funding=funding)
