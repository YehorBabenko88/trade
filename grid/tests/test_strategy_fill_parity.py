"""Parity: the experiment protocol's market fills equal the paper engine's.

``math_backtest.research.strategy_execution.market_fill_price`` re-implements
``grid.paper_engine.market_price`` (Math cannot import Grid). The same market
orders against the same stored books and trades must give the same fill
prices, bases and fees, so research results and paper-forward statistics are
computed with one execution model.
"""
import random
from decimal import Decimal as D

import pytest

from grid import paper_engine as engine

se = pytest.importorskip("math_backtest.research.strategy_execution")


def _book(rng, mid):
    bids, asks = [], []
    for k in range(rng.randint(0, 6)):
        bids.append((D(str(round(mid - 0.1 * (k + 1), 4))), D(str(round(rng.uniform(0.01, 3), 4)))))
    for k in range(rng.randint(0, 6)):
        asks.append((D(str(round(mid + 0.1 * (k + 1), 4))), D(str(round(rng.uniform(0.01, 3), 4)))))
    return bids, asks


def test_market_fill_prices_and_bases_match_paper_engine():
    rng = random.Random(42)
    policy = engine.Policy()
    for n in range(2000):
        mid = rng.uniform(50, 150)
        bids, asks = _book(rng, mid)
        book = engine.Book(n, bids, asks) if rng.random() < 0.85 else None
        side = rng.choice(("buy", "sell"))
        qty = D(str(round(rng.uniform(0.001, 10), 4)))
        trade_price = D(str(round(mid + rng.uniform(-0.2, 0.2), 4)))
        expected = engine.market_price(trade_price, side, qty, book, policy)
        got = se.market_fill_price(trade_price, side, qty, None if book is None else (bids, asks),
                                   policy.fallback_slippage_bps)
        assert got == expected, (n, side, qty, book)
        assert se.fill_fee(got[0], qty, policy.taker_fee_rate) == got[0] * qty * policy.taker_fee_rate


def test_same_orders_give_same_fills_through_match():
    """Market orders matched by the paper engine on stored trades fill at the
    price the protocol's fill function computes for the same trade and book."""
    rng = random.Random(7)
    policy = engine.Policy()
    books = [engine.Book(1_000, [(D("99.9"), D("1")), (D("99.8"), D("2"))],
                         [(D("100.1"), D("0.5")), (D("100.3"), D("4"))])]
    for n in range(200):
        side = rng.choice(("buy", "sell"))
        qty = D(str(round(rng.uniform(0.01, 6), 3)))
        order = {"id": n, "account": "fw-test", "side": side, "type": "market", "qty": qty, "price": None,
                 "tp": None, "sl": None, "reduce_only": False, "role": "entry", "placed_ms": 1_500,
                 "status": "WORKING"}
        trade = engine.Trade(2_000, f"t{n}", D("100.05"), D("1"))
        result = engine.match([order], [trade], books, policy, {})
        fill = result.fills[0]
        price, basis = se.market_fill_price(D("100.05"), side, qty, (books[0].bids, books[0].asks),
                                            policy.fallback_slippage_bps)
        assert (fill["price"], fill["basis"]) == (price, basis)
        assert fill["fee"] == se.fill_fee(price, qty, policy.taker_fee_rate)
