"""Whole-history evaluation in chunks equals one pass over the same bars."""
import math
import random
import unittest

from math_backtest.market_store import load_market_history
from math_backtest.research import experiment_protocol as ep
from math_backtest.research import full_history as fh
from math_backtest.research.strategy_spec import apply_params, normalize_spec

T0 = 1_767_225_600_000


def history(n=60_000, sd=0.0012, seed=4):
    rng = random.Random(seed)
    p, prev, rows = 100.0, 0.0, []
    for k in range(n):
        e = 0.2 * prev + rng.gauss(0, sd)
        prev = e
        o, c = p, p * math.exp(e)
        rows.append({"open_time": T0 + k * 60_000, "open": o, "high": max(o, c) * 1.0004,
                     "low": min(o, c) * 0.9996, "close": c, "volume": 1.0 + rng.random()})
        p = c
    return {"schema": "math.backtest.market-history.v1", "symbol": "BTCUSDT", "start_ms": T0,
            "end_ms": T0 + (n - 1) * 60_000, "candles_1m": rows}


SPEC = {"name": "fh", "data": {"timeframe": "1m"}, "features": [{"id": "f0", "method": "momentum", "window": 16}],
        "entry": {"mode": "threshold", "side": "long",
                  "conditions": [{"feature": "f0", "op": ">", "threshold": 0.0}]},
        "exit": {"take_profit_bps": 30, "stop_loss_bps": 60, "max_holding_bars": 400},
        "cost_model": {"taker_fee_rate": 0.00055, "maker_fee_rate": 0.0002, "funding": "assume"},
        "search": []}


class FullHistoryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.store = load_market_history(history())
        cls.doc = normalize_spec(SPEC).document()
        cls.frozen = {"params": {}, "model": {"thresholds": [0.0]}, "thresholds": None}

    def single_pass(self):
        cand = apply_params(self.doc, {})
        candles = list(self.store.iter_candles("BTCUSDT", "1m"))
        d = ep.SymbolData("BTCUSDT", candles, 60_000)
        d.features = ep.compute_features(d, None, cand["features"])
        d.vol = ep._rolling_std(d.r, cand["sizing"]["vol_lookback_bars"])
        d.trend = ep._rolling_sum(d.r, 32)
        return ep.simulate(cand, {"thresholds": [0.0]}, d, 0, len(d) - 1, cand["sizing"]["capital"], None)

    def test_chunked_run_equals_single_pass_over_the_whole_history(self):
        rets, trades, _ = self.single_pass()
        self.assertGreater(len(trades), 50)
        for chunk in (5_000, 7_777):
            with self.subTest(chunk=chunk):
                out = fh.evaluate_full_history(SPEC, self.frozen, self.store, "BTCUSDT", chunk_bars=chunk,
                                               collect_returns=True)
                ev = out["evaluated"]
                self.assertTrue(ev["whole_history"])
                self.assertEqual((ev["first_bar_ms"], ev["last_bar_ms"], ev["bars"]),
                                 (T0, T0 + 59_999 * 60_000, 60_000))
                self.assertGreater(ev["chunks"], 5)
                self.assertEqual(len(out["trades"]), len(trades))
                for a, b in zip(out["trades"], trades):
                    self.assertEqual((a["entry_t"], a["exit_t"], a["exit_reason"]),
                                     (b["entry_t"], b["exit_t"], b["exit_reason"]))
                    self.assertAlmostEqual(a["net_pnl"], b["net_pnl"], places=6)
                self.assertEqual([t for t, _ in out["returns"]], sorted(rets))
                for (t, r) in out["returns"]:
                    self.assertAlmostEqual(r, rets[t], places=9)
                self.assertTrue(out["exits"]["tp_invariant_ok"])
                self.assertFalse(out["trading_authorized"])

    def test_level_features_do_not_depend_on_the_chunks(self):
        # Pivots and the profile reach back 288 bars and the previous day's extremes a whole day.
        store = load_market_history(history(n=60_000, sd=.0006))
        spec = dict(SPEC, data={"timeframe": "15m"},
                    features=[{"id": "f0", "chain": [{"method": "lvl.touch_reaction", "params": {"side": "support"}}]},
                              {"id": "tp", "chain": [{"method": "lvl.next_level_bps", "params": {"side": "long", "min_bps": 130.0}}]},
                              {"id": "sl", "chain": [{"method": "lvl.stop_behind_bps", "params": {"side": "long"}}]}],
                    entry={"mode": "threshold", "side": "long",
                           "conditions": [{"feature": "f0", "op": ">", "threshold": 0.5}]},
                    exit={"max_holding_bars": 96, "take_profit_feature": "tp", "stop_loss_feature": "sl"})
        runs = [fh.evaluate_full_history(spec, self.frozen, store, "BTCUSDT", chunk_bars=n, collect_returns=True)["trades"]
                for n in (4000, 400, 333)]
        self.assertGreater(len(runs[0]), 10)
        for other in runs[1:]:
            self.assertEqual([(t["entry_t"], t["exit_t"], t["exit_reason"]) for t in other],
                             [(t["entry_t"], t["exit_t"], t["exit_reason"]) for t in runs[0]])

    def test_a_strategy_that_needs_the_order_book_is_refused_not_empty(self):
        from math_backtest.research.book_strategies import strategy
        with self.assertRaisesRegex(fh.FullHistoryError, "BookFeatures"):
            fh.evaluate_full_history(strategy("absorption"), self.frozen, self.store, "BTCUSDT")

    def test_a_window_reports_its_own_bounds(self):
        out = fh.evaluate_full_history(SPEC, self.frozen, self.store, "BTCUSDT", start_ms=T0 + 600_000,
                                       end_ms=T0 + 20_000 * 60_000, chunk_bars=3000)
        self.assertEqual(out["evaluated"]["first_bar_ms"], T0 + 600_000)
        self.assertEqual(out["evaluated"]["bars"], 20_000 - 10 + 1)

    def test_api_entry_point_and_protocol_reports_seen_bars(self):
        import market_compute_api as api
        h = history(n=6000)
        out = api.run_full_history_evaluation({"schema": "math.experiment.full-history.request.v1", "spec": SPEC,
                                               "final_model": self.frozen, "history": h, "symbol": "BTCUSDT",
                                               "chunk_bars": 1000})
        self.assertEqual(out["evaluated"]["bars"], 6000)
        self.assertTrue(out["evaluated"]["whole_history"])
        with self.assertRaisesRegex(ValueError, "FULL_HISTORY_FINAL_MODEL"):
            api.run_full_history_evaluation({"schema": "math.experiment.full-history.request.v1", "spec": SPEC,
                                             "final_model": {}, "history": h, "symbol": "BTCUSDT"})


if __name__ == "__main__":
    unittest.main()
