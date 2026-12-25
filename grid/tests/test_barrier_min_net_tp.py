"""Research barrier simulation: a TP nets >= 1 % after fees and slippage."""
import random
from datetime import datetime, timedelta, timezone

import pytest

from grid.barrier_simulator import min_net_tp_bps, simulate_barrier
from grid.trading_evaluation import evaluate_trades

T = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _bars(n, seed, sd=.003):
    rng = random.Random(seed)
    p, out = 100.0, []
    for k in range(n):
        o = p
        p *= 1 + rng.gauss(0, sd)
        out.append({"ts": T + timedelta(minutes=k + 1), "open": o, "high": max(o, p) * 1.001,
                    "low": min(o, p) * .999, "close": p})
    return out


@pytest.mark.parametrize("side", [1, -1])
def test_min_net_tp_formula_nets_exactly_one_percent(side):
    tp = min_net_tp_bps(5.5, 1.5, 1.0, side)
    e, q = 100.0, 1.0
    x = e * (1 + side * tp / 1e4)
    net = side * q * (x - e) - (5.5 + 1.5) / 1e4 * (e * q + x * q)
    assert net == pytest.approx(0.01 * e * q, abs=1e-12)


def test_default_40bp_tp_is_lifted_and_every_tp_trade_nets_one_percent():
    trades = []
    for seed in range(300):
        sig = {"symbol": "BTC", "setup_type": "X", "event_ts": T, "direction": "LONG" if seed % 2 else "SHORT"}
        r = simulate_barrier(sig, _bars(240, seed), tp_bps=40, sl_bps=60, horizon_bars=240, min_net_profit_pct=1.0)
        assert r["tp_lifted"] and r["tp_bps"] > 110
        trades.append(r)
    m = evaluate_trades(trades)["overall"]
    assert m["exits"]["TP"] > 10
    assert m["tp_below_min_net"] == 0 and m["tp_min_net_pct"] >= 1.0 - 1e-9
    assert sum(m["exits"].values()) == len(trades)
    # without the policy the same 40 bp "TP" nets about 0.26 %, below the minimum
    old = simulate_barrier({"symbol": "BTC", "event_ts": T, "direction": "LONG"},
                           [{"ts": T + timedelta(minutes=1), "open": 100, "high": 100.5, "low": 99.9, "close": 100.2}],
                           tp_bps=40, sl_bps=60, horizon_bars=1)
    assert old["exit_reason"] == "TP" and old["net_pnl"] < 0.01 * 100
