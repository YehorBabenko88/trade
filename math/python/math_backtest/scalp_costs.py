"""Position-notional net return for fee-aware historical targets."""

MIN_NET_TARGET = .01


def target_price(entry, side, entry_fee, exit_fee, minimum=MIN_NET_TARGET):
    """Solve side*(exit/entry-1) - entry_fee - exit_fee*(exit/entry) = minimum."""
    return entry * (side + minimum + entry_fee) / (side - exit_fee)


def eligible_target(entry, target, side, entry_fee, exit_fee):
    boundary = target_price(entry, side, entry_fee, exit_fee)
    return target >= boundary if side > 0 else target <= boundary


def meets_net_target(entry, target, side, entry_fee, exit_fee, minimum):
    """Compare without division, including for Decimal execution prices."""
    return side * (target - entry) - entry * entry_fee - target * exit_fee >= entry * minimum
