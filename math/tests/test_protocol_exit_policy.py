"""experiment_protocol applies the exit policy: TP >= 1 % net, unreachable TP skips."""
import math
import random
import unittest

from math_backtest.research import experiment_protocol as ep
from math_backtest.research import exit_policy as xp

T0 = 1_767_225_600_000
STEP5 = 300_000


def history(nbars=3000, sd=0.01, seed=11):
    rng = random.Random(seed)
    p, prev, rows = 100.0, 0.0, []
    for b in range(nbars):
        e = 0.3 * prev + rng.gauss(0, sd)
        prev = e
        for m in range(5):
            o, c = p * math.exp(e * m / 5), p * math.exp(e * (m + 1) / 5)
            rows.append({"open_time": T0 + (b * 5 + m) * 60_000, "open": o, "high": max(o, c) * 1.002,
                         "low": min(o, c) * 0.998, "close": c, "volume": 1.0})
        p *= math.exp(e)
    return {"schema": "math.backtest.market-history.v1", "symbol": "BTCUSDT", "start_ms": T0,
            "end_ms": T0 + (nbars * 5 - 1) * 60_000, "candles_1m": rows}


def request(h, exit_):
    spec = {"name": "t", "data": {"timeframe": "5m"}, "features": [{"id": "f0", "method": "momentum", "window": 8}],
            "entry": {"mode": "linear_forecast", "forecast": {"feature": "f0", "min_edge_bps": 0}},
            "exit": exit_,
            "cost_model": {"taker_fee_rate": 0.00055, "maker_fee_rate": 0.0002, "fallback_half_spread_bps": 1.0,
                           "fallback_slippage_bps": 2.0, "funding": "assume"},
            "search": []}
    nb = len(h["candles_1m"]) // 5
    return {"schema": ep.REQUEST_SCHEMA, "spec": spec, "histories": [h], "start_ms": h["start_ms"],
            "end_ms": h["start_ms"] + (nb - 1) * STEP5,
            "protocol": {"folds": 3, "min_trades": 1, "bootstrap": 50, "ablations": False}}


class ProtocolExitPolicyTest(unittest.TestCase):
    def test_spec_tp_below_minimum_is_lifted_and_every_tp_nets_one_percent(self):
        res = ep.run_protocol(request(history(), {"take_profit_bps": 20, "stop_loss_bps": 150,
                                                  "max_holding_bars": 96}))
        ex = res["exits"]
        self.assertGreater(ex["exits"]["TP"], 0, ex)
        self.assertGreater(ex["tp_lifted_to_min_net"], 0)
        self.assertTrue(ex["tp_invariant_ok"], ex)
        self.assertGreaterEqual(ex["tp_min_net_pct"], 1.0 - 1e-9)
        self.assertEqual(ex["policy"]["min_net_profit_pct"], 1.0)
        for t in res["trades_sample"]:
            if xp.classify_exit(t["exit_reason"]) == "TP":
                self.assertGreaterEqual(t["net_pnl"] / t["entry_notional"], 0.01 - 1e-9)

    def test_one_bar_horizon_with_a_tp_is_skipped_with_a_reason(self):
        res = ep.run_protocol(request(history(sd=0.002), {"take_profit_bps": 20, "stop_loss_bps": 20,
                                                          "max_holding_bars": 1}))
        self.assertEqual(res["oos"]["trades"], 0)
        self.assertGreater(res["exits"]["skipped"][xp.TP_BELOW_MIN_NET], 0)

    def test_time_exit_spec_is_counted_as_timeout_not_tp(self):
        res = ep.run_protocol(request(history(sd=0.002), {"max_holding_bars": 2}))
        ex = res["exits"]
        self.assertEqual(ex["exits"]["TP"], 0)
        self.assertEqual(ex["exits"]["TIMEOUT"], ex["trades"])


if __name__ == "__main__":
    unittest.main()
