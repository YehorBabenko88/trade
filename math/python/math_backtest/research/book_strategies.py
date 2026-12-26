"""Order-book and level strategies as StrategySpec documents.

Each strategy is data for the experiment protocol (walk-forward with purge
and embargo, sealed holdout, costs from the cost model, DSR/SPA, baselines,
ablations): a 0/1 signal chain from ``math_research_methods.nodes.book`` /
``.levels`` plus exits at levels:

* take-profit at the first level in the trade direction that nets at least
  the minimum of ``exit_policy`` (1 % by default) after the round-trip costs
  (``lvl.next_level_bps`` with ``min_bps`` = :func:`min_net_tp_bps`); an
  entry with no such level is skipped (``TP_BELOW_MIN_NET``), and the
  protocol re-checks the floor at the signal and at the fill.
  A break-even exit is never a take-profit;
* stop behind the density (``book.wall_stop_bps``) or behind the level
  (``lvl.stop_behind_bps``).

Strategies (``TEMPLATES``):

* ``density_bounce_level``: bounce from a density that sits at a level (wall +
  level confluence), entered on the retest;
* ``breakout_eaten``: breakout through a level after aggressors ate the wall;
* ``false_breakout``: back behind the level after the carrying wall was pulled;
* ``absorption``: large aggressor delta into resting liquidity, price unchanged;
* ``level_imbalance_filter``: the plain level bounce (``lvl.touch_reaction``)
  filtered by the book imbalance at the level; the protocol's ablation drops
  the filter and reports its contribution.

``liquidity="band"`` swaps walls for the notional within ``band`` bps of mid,
so the strategies also run on band-only books (Binance ``bookDepth``);
``density_bounce_level`` needs walls (a level-resolved book).

Nothing here grants trading or execution authority.
"""
from __future__ import annotations

from .exit_policy import DEFAULT_EXIT_POLICY, ExitCosts, min_take_profit_price
from .strategy_spec import DEFAULT_COST_MODEL, TIMEFRAMES, requires_for_types

TEMPLATES = ("density_bounce_level", "breakout_eaten", "false_breakout", "absorption", "level_imbalance_filter")


def min_net_tp_bps(cost, timeframe, max_holding_bars, policy=DEFAULT_EXIT_POLICY):
    """Distance (bps from the signal close) of the protocol's minimum-net
    take-profit for a long market entry: ``exit_policy.min_take_profit_price``
    with the entry spread/slippage, both fees and the expected funding over
    the hold. Used as ``lvl.next_level_bps.min_bps`` so the TP is the first
    level that nets the minimum."""
    perpetual = cost.get("perpetual", True) and cost.get("funding", "data") != "none"
    costs = ExitCosts(cost["taker_fee_rate"], cost["maker_fee_rate"], 0.0, 0.0,
                      cost["assumed_funding_bps_per_8h"] if perpetual else 0.0)
    entry = 1.0 + (cost["fallback_half_spread_bps"] + cost["fallback_slippage_bps"]) / 1e4
    hold_ms = max_holding_bars * TIMEFRAMES[timeframe]
    return (min_take_profit_price("long", entry, costs, policy, hold_ms) - 1.0) * 1e4


def chain_input_types(chain):
    """Source types the chain's steps read (registry ports; step k > 0 reads
    its first input from the previous step)."""
    from math_research_methods import default_registry
    reg = default_registry()
    out = set()
    for k, step in enumerate(chain):
        spec = reg.get(step["method"])
        for j, p in enumerate(spec.inputs):
            if k > 0 and j == 0:
                continue
            out.add(p.types[0])
    return out


def _f(fid, method, **params):
    return {"id": fid, "chain": [{"method": method, "params": params}]}


def strategy(name, side="long", *, timeframe="5m", liquidity="wall", band=20, symbols=(), cost_model=None,
             max_holding_bars=144, atr=14, policy=DEFAULT_EXIT_POLICY):
    """Raw StrategySpec document (normalize with ``normalize_spec``)."""
    if name not in TEMPLATES:
        raise ValueError(f"UNKNOWN_TEMPLATE:{name}")
    if side not in ("long", "short"):
        raise ValueError("BAD_SIDE")
    cost = dict(DEFAULT_COST_MODEL, **(cost_model or {}))
    floor = round(min_net_tp_bps(cost, timeframe, max_holding_bars, policy), 4)
    tp = _f("tp", "lvl.next_level_bps", side=side, min_bps=floor)
    level_stop = _f("sl", "lvl.stop_behind_bps", side=side, atr=atr)
    wall_stop = _f("sl", "book.wall_stop_bps", side=side, atr=atr)
    conditions = [{"feature": "sig", "op": ">", "threshold": 0.5, "threshold_kind": "value"}]
    if name == "density_bounce_level":
        features = [_f("sig", "book.sig_density_bounce", side=side, atr=atr), tp, wall_stop]
    elif name == "breakout_eaten":
        features = [_f("sig", "book.sig_breakout_eaten", side=side, liquidity=liquidity, band=band, atr=atr), tp,
                    level_stop]
    elif name == "false_breakout":
        features = [_f("sig", "book.sig_false_breakout", side=side, liquidity=liquidity, band=band, atr=atr), tp,
                    level_stop]
    elif name == "absorption":
        features = [_f("sig", "book.sig_absorption", side=side, liquidity=liquidity, band=band, atr=atr), tp,
                    wall_stop if liquidity == "wall" else level_stop]
    else:
        features = [_f("touch", "lvl.touch_reaction", side="support" if side == "long" else "resistance", atr=atr),
                    _f("imb", "book.level_depth_asymmetry", band=band, atr=atr), tp, level_stop]
        conditions = [{"feature": "touch", "op": ">", "threshold": 0.5, "threshold_kind": "value"},
                      {"feature": "imb", "op": ">" if side == "long" else "<",
                       "threshold": 0.6 if side == "long" else 0.4, "threshold_kind": "train_quantile"}]
    types = set()
    for f in features:
        types |= chain_input_types(f["chain"])
    requires, _ = requires_for_types(types)
    raw = {"name": f"book.{name}.{side}.{liquidity}"[:64],
           "source": {"kind": "strategy-spec-v1", "ref": f"book_strategies:{name}:{side}:{liquidity}"},
           "data": {"timeframe": timeframe, "symbols": list(symbols),
                    "requires": {k: v for k, v in requires.items() if v}},
           "features": features,
           "entry": {"mode": "threshold", "side": side, "conditions": conditions},
           "exit": {"max_holding_bars": max_holding_bars, "take_profit_feature": "tp", "stop_loss_feature": "sl"},
           "horizon_bars": max_holding_bars}
    if cost_model:
        raw["cost_model"] = dict(cost_model)
    return raw


def all_strategies(*, liquidity="wall", **kw):
    """Every template on both sides (``density_bounce_level`` only with walls)."""
    out = []
    for name in TEMPLATES:
        if name == "density_bounce_level" and liquidity != "wall":
            continue
        for side in ("long", "short"):
            out.append(strategy(name, side, liquidity=liquidity, **kw))
    return out
