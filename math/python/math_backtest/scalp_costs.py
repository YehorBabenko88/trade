"""Position-notional net return for fee-aware historical targets.

Thin compatibility layer: the formula lives in
``math_backtest.research.exit_policy`` (fees + spread/slippage on the TP fill
+ expected funding, docs/EXIT-POLICY.md). With the default zero slippage and
funding the results are the fee-only ones this module always gave.
"""
from .research.exit_policy import ExitCosts, meets_min_net, min_tp_price

MIN_NET_TARGET = .01
# Assumed adverse move of a market exit and funding per settlement. Funding is a
# cost whatever the direction: 1 bp is the exchange's base rate.
SLIPPAGE_BPS = 2.0
FUNDING_BPS_PER_8H = 1.0
FUNDING_MS = 8 * 3_600_000


def target_price(entry, side, entry_fee, exit_fee, minimum=MIN_NET_TARGET, *, exit_adverse_bps=0.0,
                 funding_bps_per_8h=0.0, holding_ms=0, stop=None):
    """Least favourable target with net >= ``minimum`` of the entry notional.
    Fee-only: side*(exit/entry-1) - entry_fee - exit_fee*(exit/entry) = minimum."""
    costs = ExitCosts(float(entry_fee), float(exit_fee), 0.0, float(exit_adverse_bps), float(funding_bps_per_8h))
    return min_tp_price(side, entry, costs, minimum, holding_ms, stop)


def funding_paid(entry_ms, exit_ms, notional, bps=FUNDING_BPS_PER_8H):
    """Funding of the settlements (00, 08, 16 UTC) in ``(entry_ms, exit_ms]``."""
    return notional * bps / 1e4 * (exit_ms // FUNDING_MS - entry_ms // FUNDING_MS)


def eligible_target(entry, target, side, entry_fee, exit_fee, **costs):
    """``costs``: the keyword arguments of ``target_price``."""
    boundary = target_price(entry, side, entry_fee, exit_fee, **costs)
    return target >= boundary if side > 0 else target <= boundary


def meets_net_target(entry, target, side, entry_fee, exit_fee, minimum, *, exit_adverse=0, funding=0):
    """Compare without division, including for Decimal execution prices."""
    return meets_min_net(side, entry, target, entry_fee, exit_fee, minimum, exit_adverse=exit_adverse,
                         funding=funding)
