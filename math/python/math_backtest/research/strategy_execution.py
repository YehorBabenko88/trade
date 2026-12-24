"""Fill arithmetic shared by the Grid paper terminal and the experiment protocol.

``market_fill_price`` is the exact arithmetic of Grid's paper engine
(``grid/paper_engine.market_price``): a market order is priced at the
reference trade plus the impact of walking the stored book (latest snapshot)
for the order quantity; beyond the stored depth the remainder is priced at
the last level; without a usable book the price moves
``fallback_slippage_bps`` against the order. ``fill_fee`` is
``price x quantity x rate`` (Math ``paper_entry_fee``). A Grid test feeds the
same orders to both and requires identical fills.

``bar_market_fill`` is the bar-level version the protocol uses: the reference
is the next eligible bar OPEN after the signal (latency), a half spread is
added explicitly (bars carry no bid/ask; the paper terminal fills on trade
prints that already contain it), and the book (when stored) prices impact
and, optionally, bounds participation (partial fills). Every assumption used
in place of missing data is reported in ``basis``.
"""
from __future__ import annotations

from decimal import Decimal

D = Decimal


def _dec(value):
    return value if isinstance(value, Decimal) else D(str(value))


def market_fill_price(reference, side, qty, book, fallback_slippage_bps):
    """(price, basis) of a market fill on ``reference``; Decimal arithmetic.

    ``book``: ``None`` or ``(bids, asks)``, each ``[(price, qty), ...]`` best first.
    """
    reference, qty = _dec(reference), _dec(qty)
    if book is not None:
        levels = book[1] if side == "buy" else book[0]
        if levels:
            best = _dec(levels[0][0])
            left, cost, last = qty, D(0), best
            for p, q in levels:
                p, q = _dec(p), _dec(q)
                take = min(left, q)
                cost += take * p
                left -= take
                last = p
                if left <= 0:
                    break
            basis = "book_depth"
            if left > 0:
                cost += left * last
                basis = "book_depth_exhausted"
            vwap = cost / qty
            impact = (vwap - best) if side == "buy" else (best - vwap)
            impact = max(impact, D(0))
            return (reference + impact if side == "buy" else reference - impact), basis
    fraction = _dec(fallback_slippage_bps) / D(10000)
    factor = D(1) + fraction if side == "buy" else D(1) - fraction
    return reference * factor, "fallback_bps"


def fill_fee(price, qty, rate):
    return _dec(price) * _dec(qty) * _dec(rate)


def book_at(books, t, max_age_ms):
    """Latest book summary with ``book.t <= t`` and at most ``max_age_ms`` old (bisect)."""
    if not books:
        return None
    lo, hi = 0, len(books)
    while lo < hi:
        mid = (lo + hi) // 2
        if books[mid]["t"] <= t:
            lo = mid + 1
        else:
            hi = mid
    if lo == 0:
        return None
    b = books[lo - 1]
    return b if t - b["t"] <= max_age_ms else None


def bar_market_fill(reference, side, qty, book, cost):
    """Bar-level market fill. Returns dict(price, qty, half_spread_bps,
    impact_bps, basis) with float prices; ``qty`` may be reduced (partial)."""
    basis = {}
    if book is not None and book.get("bids") and book.get("asks"):
        bid, ask = float(book["bids"][0][0]), float(book["asks"][0][0])
        mid = (bid + ask) / 2
        half_spread_bps = max(0.0, (ask - bid) / mid * 1e4 / 2) if mid > 0 else cost["fallback_half_spread_bps"]
        basis["spread"] = "BOOK"
        levels = book["asks"] if side == "buy" else book["bids"]
        participation = cost.get("max_book_participation")
        if participation is not None:
            depth = sum(float(q) for _, q in levels)
            cap = depth * float(participation)
            if qty > cap:
                basis["partial_fill"] = "BOOK_PARTICIPATION"
                qty = cap
        if qty <= 0:
            return {"price": None, "qty": 0.0, "half_spread_bps": half_spread_bps, "impact_bps": 0.0,
                    "basis": basis}
        price, how = market_fill_price(reference, side, qty,
                                       ([(D(str(p)), D(str(q))) for p, q in book["bids"]],
                                        [(D(str(p)), D(str(q))) for p, q in book["asks"]]),
                                       cost["fallback_slippage_bps"])
        basis["slippage"] = "BOOK_DEPTH" if how == "book_depth" else "BOOK_DEPTH_EXHAUSTED"
    else:
        half_spread_bps = float(cost["fallback_half_spread_bps"])
        basis["spread"] = "ASSUMED_BOUNDED"
        basis["slippage"] = "ASSUMED_BOUNDED"
        price, _ = market_fill_price(reference, side, qty, None, cost["fallback_slippage_bps"])
    price = float(price)
    impact_bps = abs(price - float(reference)) / float(reference) * 1e4
    sign = 1.0 if side == "buy" else -1.0
    price *= 1.0 + sign * half_spread_bps / 1e4
    return {"price": price, "qty": float(qty), "half_spread_bps": half_spread_bps, "impact_bps": impact_bps,
            "basis": basis}
