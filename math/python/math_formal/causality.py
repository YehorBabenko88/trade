"""Causality checker of a composition graph; an exact mirror of ``TradeLean.Causality``.

A graph is a list of nodes ``{"parents": [int], "delay": int, "lag": int}``:

* ``delay`` - the node reads its inputs only at times ``<= t - delay`` (a negative
  delay is a look-ahead, e.g. the forward label);
* ``lag``   - the declared availability lag: the value at ``t`` must depend only on
  stored inputs at times ``<= t - lag``.

:func:`is_causal` accepts a graph when it is topologically indexed (each parent has a
smaller index: no cycle, no dangling parent) and every declared lag is at most the
minimal cumulative path delay. ``lean/TradeLean/Causality.lean`` proves this check
sound (``isCausal_sound``); ``math/tests/test_lean_vectors_causality.py`` checks that
this Python function returns exactly what the Lean definition computes.
"""
from __future__ import annotations


def _node(nodes, v):
    if 0 <= v < len(nodes):
        n = nodes[v]
        return tuple(int(p) for p in n.get("parents", ())), int(n.get("delay", 0)), int(n.get("lag", 0))
    return (), 0, 0          # Lean: g.nodes.getD v default


def min_delays(nodes):
    """Minimal cumulative delay per node (``None`` = no dependency on stored inputs),
    with the same fuel bound (``len(nodes)``) as Lean's ``minDelay g g.size``."""
    memo = {}

    def go(fuel, v):
        if fuel == 0:
            return None
        key = (fuel, v)
        if key in memo:
            return memo[key]
        parents, delay, _ = _node(nodes, v)
        if not parents:
            out = delay
        else:
            finite = [x for x in (go(fuel - 1, p) for p in parents) if x is not None]
            out = delay + min(finite) if finite else None
        memo[key] = out
        return out

    return [go(len(nodes), v) for v in range(len(nodes))]


def topological(nodes):
    return all(p < v for v in range(len(nodes)) for p in _node(nodes, v)[0])


def is_causal(nodes):
    if not topological(nodes):
        return False
    return all(m is None or _node(nodes, v)[2] <= m for v, m in enumerate(min_delays(nodes)))


SOURCES = ("returns", "peer_returns")


def composition_graph(methods=None, keys=None):
    """Index a named method catalog (``series_composition.METHODS`` by default) as a
    Lean-shaped graph in the topological order ``series_composition._order`` produces.

    A method may carry ``lag_bars`` (declared lag) and ``delay_bars`` (read delay);
    both default to 0, which is how ``series_composition`` evaluates every method:
    on the returns of bars up to and including the decision bar.
    """
    from math_backtest.research import series_composition as sc
    methods = sc.METHODS if methods is None else methods
    keys = list(methods) if keys is None else list(keys)
    saved = sc.METHODS
    try:
        sc.METHODS = methods
        order = sc._order(keys)
    finally:
        sc.METHODS = saved
    names = [*SOURCES, *order]
    index = {k: i for i, k in enumerate(names)}
    nodes = []
    for key in names:
        m = methods.get(key) if key not in SOURCES else None
        nodes.append({"parents": [index[p] for p in (m.parents if m else ())],
                      "delay": int(getattr(m, "delay_bars", 0) or 0),
                      "lag": int(getattr(m, "lag_bars", 0) or 0)})
    return names, nodes
