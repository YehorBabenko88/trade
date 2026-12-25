"""Microstructure nodes from book snapshots and the per-bar trade tape.

Book inputs are top-of-book snapshots aligned to bar closes (the last
snapshot inside each bar). Grid's history document does not carry them yet:
see :mod:`math_research_methods.inputs` for the ``math.book-snapshots.v1``
document and the converter from Grid's ``orderbook_snapshots`` rows. The trade
tape is the per-minute buy/sell volume of ``trade_aggregates_1m`` summed to
the bar; Kyle's lambda here is a bar-level regression proxy, not a
trade-by-trade estimate.
"""
from __future__ import annotations

import math

from .. import typesys as T
from .._num import finite, mean, ols, tail
from ..spec import MethodSpec, Output, Param, port

BOOK = port("book", T.BOOK_SNAPSHOT_SERIES)
TAPE = port("tape", T.TRADE_TAPE)
RET = port("returns", T.RETURN_SERIES, units={"bps"})
PROV = {"module": "math_research_methods.nodes.microstructure"}


def _valid(s):
    return (s is not None and s["bid"] > 0 and s["ask"] >= s["bid"] and s["bid_size"] >= 0
            and s["ask_size"] >= 0 and s["bid_size"] + s["ask_size"] > 0)


def _book_tail(inputs, n):
    rows = tail(inputs[0], n)
    return None if rows is None or not all(_valid(s) for s in rows) else rows


def _imbalance(inputs, p):
    rows = _book_tail(inputs, 1)
    if rows is None:
        return None
    s = rows[0]
    return finite((s["bid_size"] - s["ask_size"]) / (s["bid_size"] + s["ask_size"]))


def order_flow_imbalance(prev, cur):
    """Cont, Kukanov & Stoikov (2014) top-of-book order-flow event e_t."""
    e = 0.0
    if cur["bid"] >= prev["bid"]:
        e += cur["bid_size"]
    if cur["bid"] <= prev["bid"]:
        e -= prev["bid_size"]
    if cur["ask"] <= prev["ask"]:
        e -= cur["ask_size"]
    if cur["ask"] >= prev["ask"]:
        e += prev["ask_size"]
    return e


def _ofi(inputs, p):
    rows = _book_tail(inputs, p["window"] + 1)
    if rows is None:
        return None
    flow = math.fsum(order_flow_imbalance(a, b) for a, b in zip(rows, rows[1:]))
    depth = mean([(s["bid_size"] + s["ask_size"]) / 2 for s in rows])
    return finite(flow / depth) if depth > 0 else None


def _microprice(inputs, p):
    rows = _book_tail(inputs, 1)
    if rows is None:
        return None
    s = rows[0]
    mid = (s["bid"] + s["ask"]) / 2
    micro = (s["ask"] * s["bid_size"] + s["bid"] * s["ask_size"]) / (s["bid_size"] + s["ask_size"])
    return finite((micro - mid) / mid * 1e4)


def _tape_tail(inputs, n):
    rows = tail(inputs[0], n)
    return None if rows is None or any(b < 0 or s < 0 for b, s, _ in rows) else rows


def _sign_imbalance(inputs, p):
    rows = _tape_tail(inputs, p["window"])
    if rows is None:
        return None
    buy = math.fsum(r[0] for r in rows)
    sell = math.fsum(r[1] for r in rows)
    return finite((buy - sell) / (buy + sell)) if buy + sell > 0 else 0.0


def _kyle(inputs, p):
    rows = _tape_tail(inputs, p["window"])
    rets = tail(inputs[1], p["window"])
    if rows is None or rets is None:
        return None
    scale = mean([b + s for b, s, _ in rows])
    if not scale > 0:
        return None
    flow = [(b - s) / scale for b, s, _ in rows]
    fit = ols(flow, rets)
    return None if fit is None else finite(fit[1])


def _cvd_divergence(inputs, p):
    """Aggressor imbalance minus the price response it would explain.

    ``I = (buy - sell) / (buy + sell)`` over the window (in [-1, 1]);
    ``P = clip(R / (sd(r) * sqrt(w)), -1, 1)`` with ``R`` the window return and
    ``sd(r)`` the per-bar return deviation in the window. ``I - P`` > 0: taker
    buying that price did not follow (passive sellers absorbed it); < 0: the
    mirror case. Range [-2, 2]."""
    w = p["window"]
    rows = _tape_tail(inputs, w)
    rets = tail(inputs[1], w)
    if rows is None or rets is None:
        return None
    buy = math.fsum(r[0] for r in rows)
    sell = math.fsum(r[1] for r in rows)
    if not buy + sell > 0:
        return None
    imbalance = (buy - sell) / (buy + sell)
    m = math.fsum(rets) / w
    s = math.sqrt(math.fsum((x - m) ** 2 for x in rets) / w)
    if not s > 1e-12:
        return finite(imbalance)
    move = max(-1.0, min(1.0, math.fsum(rets) / (s * math.sqrt(w))))
    return finite(imbalance - move)


def _activity_ratio(inputs, p):
    """Trades in the last ``short`` bars over the mean of the last ``long``
    bars (per bar): < 1 quiet / illiquid, > 1 active."""
    short, long_ = p["short"], p["long"]
    if short >= long_:
        return None
    rows = _tape_tail(inputs, long_)
    if rows is None:
        return None
    den = math.fsum(r[2] for r in rows) / long_
    if not den > 0:
        return None
    return finite(math.fsum(r[2] for r in rows[-short:]) / short / den)


METHODS = (
    MethodSpec("micro.book_imbalance", "1.0.0", "microstructure", (BOOK,),
               Output(T.SCALAR_FEATURE, "ratio", lo=-1, hi=1), _imbalance, lookback=lambda p: 1,
               description="Top-of-book size imbalance (bid - ask) / (bid + ask) at the bar close.", provenance=PROV),
    MethodSpec("micro.ofi", "1.0.0", "microstructure", (BOOK,), Output(T.SCALAR_FEATURE, "ratio"), _ofi,
               {"window": Param(16, 1, 256)}, lookback=lambda p: p["window"] + 1,
               description="Order-flow imbalance summed over bar-close snapshots / mean top depth.",
               provenance={**PROV, "reference": "Cont, Kukanov & Stoikov (2014)"}),
    MethodSpec("micro.microprice_dev", "1.0.0", "microstructure", (BOOK,), Output(T.SCALAR_FEATURE, "bps"),
               _microprice, lookback=lambda p: 1,
               description="Size-weighted microprice minus mid, bps of mid.",
               provenance={**PROV, "reference": "Stoikov (2018)"}),
    MethodSpec("micro.trade_sign_imbalance", "1.0.0", "microstructure", (TAPE,),
               Output(T.SCALAR_FEATURE, "ratio", lo=-1, hi=1), _sign_imbalance, {"window": Param(16, 1, 512)},
               lookback=lambda p: p["window"],
               description="(buy - sell) / (buy + sell) aggressor volume over the window.", provenance=PROV),
    MethodSpec("micro.kyle_lambda", "1.0.0", "microstructure", (TAPE, RET), Output(T.SCALAR_FEATURE, "bps"), _kyle,
               {"window": Param(64, 16, 512)}, lookback=lambda p: p["window"], fitted=True,
               fit_window="rolling window OLS of bar return on normalised signed volume",
               description="Price impact proxy: bps of return per unit of normalised signed volume.",
               provenance={**PROV, "reference": "Kyle (1985); bar-level proxy"}),
    MethodSpec("micro.cvd_divergence", "1.0.0", "microstructure", (TAPE, RET),
               Output(T.SCALAR_FEATURE, "ratio", lo=-2, hi=2), _cvd_divergence, {"window": Param(16, 2, 512)},
               lookback=lambda p: p["window"],
               description="Aggressor (CVD) imbalance minus the normalised window price move: > 0 taker buying "
                           "absorbed without a price rise, < 0 the mirror case.", provenance=PROV),
    MethodSpec("micro.activity_ratio", "1.0.0", "microstructure", (TAPE,), Output(T.SCALAR_FEATURE, "ratio", lo=0),
               _activity_ratio, {"short": Param(4, 1, 256), "long": Param(96, 4, 2048)},
               lookback=lambda p: p["long"],
               description="Trade count per bar over the last `short` bars / over the last `long` bars "
                           "(liquidity regime: < 1 quiet).", provenance=PROV),
)
