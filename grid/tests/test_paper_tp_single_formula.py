"""Grid's paper TP check and Math's exit policy are one formula."""
from decimal import Decimal as D

import pytest

from grid import paper_engine as e
from math_backtest.research.exit_policy import ExitCosts, min_tp_price


@pytest.mark.parametrize("side,sign", [("buy", 1), ("sell", -1)])
def test_paper_boundary_is_the_exit_policy_minimum(side, sign):
    p = e.Policy()
    rate = max(p.maker_fee_rate, p.taker_fee_rate)
    entry = D("100")
    boundary = min_tp_price(sign, float(entry), ExitCosts(float(rate), float(rate)), float(p.min_net_tp_fraction))
    inside = D(str(boundary)) + sign * D("0.0001")
    short = D(str(boundary)) - sign * D("0.0001")
    assert e.profitable_tp(side, entry, inside, p)
    assert not e.profitable_tp(side, entry, short, p)
    # a breakeven-plus-fees target is never a take-profit
    assert not e.profitable_tp(side, entry, entry * (1 + sign * 2 * rate), p)
