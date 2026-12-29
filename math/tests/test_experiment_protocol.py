"""StrategySpec, experiment protocol, execution model and selection statistics."""
import copy
import json
import math
import os
import random
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from math_backtest.research import strategy_spec as ss
from math_backtest.research import experiment_protocol as ep
from math_backtest.research import protocol_statistics as ps
from math_backtest.research.experiment_job import run_experiment_job
from math_backtest.research.strategy_execution import bar_market_fill, market_fill_price

T0 = 1_767_225_600_000
STEP5 = 300_000


def history(symbol="BTCUSDT", nbars=3000, phi=0.5, sd=0.002, seed=3, start=T0, funding=None):
    """5m bars with AR(1) returns, expanded to 1m candles (linear inside the bar)."""
    rng = random.Random(seed)
    p, prev, rows = 100.0, 0.0, []
    for b in range(nbars):
        e = phi * prev + rng.gauss(0, sd)
        prev = e
        for m in range(5):
            o, c = p * math.exp(e * m / 5), p * math.exp(e * (m + 1) / 5)
            rows.append({"open_time": start + (b * 5 + m) * 60_000, "open": o, "high": max(o, c) * 1.00005,
                         "low": min(o, c) * 0.99995, "close": c, "volume": 1.0})
        p *= math.exp(e)
    doc = {"schema": "math.backtest.market-history.v1", "symbol": symbol, "start_ms": start,
           "end_ms": start + (nbars * 5 - 1) * 60_000, "candles_1m": rows}
    if funding is not None:
        doc["derivatives"] = [{"open_time": start + k * 3_600_000, "funding_rate": funding}
                              for k in range(nbars * 5 // 60)]
    return doc


def spec(**kw):
    raw = {"name": "t", "data": {"timeframe": "5m"}, "features": [{"id": "f0", "method": "momentum", "window": 8}],
           "entry": {"mode": "linear_forecast", "forecast": {"feature": "f0", "min_edge_bps": 0}},
           "exit": {"max_holding_bars": 1},
           "cost_model": {"taker_fee_rate": 0.0, "maker_fee_rate": 0.0, "fallback_half_spread_bps": 0.5,
                          "fallback_slippage_bps": 0.5, "funding": "none"},
           "search": [{"path": "entry.forecast.min_edge_bps", "values": [0, 2]}]}
    raw.update(kw)
    return raw


def request(h, s=None, **kw):
    nb = len(h["candles_1m"]) // 5
    out = {"schema": ep.REQUEST_SCHEMA, "spec": s or spec(), "histories": [h], "start_ms": h["start_ms"],
           "end_ms": h["start_ms"] + (nb - 1) * STEP5, "protocol": {"folds": 4, "min_trades": 10, "bootstrap": 100}}
    out.update(kw)
    return out


class ProtocolNormalizationTest(unittest.TestCase):
    def test_registration_uses_math_defaults_without_job_selector(self):
        from market_compute_api import normalize_experiment_protocol
        defaults = normalize_experiment_protocol()
        self.assertNotIn("fold_index", defaults)
        self.assertEqual(defaults, normalize_experiment_protocol({"folds": 4, "seed": 0}))
        self.assertNotEqual(defaults, normalize_experiment_protocol({"seed": 1}))
        for raw in ([], False, {"folds": 0}, {"unknown": 1}, {"fold_index": None}, {"reveal_holdout": True}):
            with self.subTest(raw=raw), self.assertRaisesRegex(ValueError, "BAD_PROTOCOL"):
                normalize_experiment_protocol(raw)


class StrategySpecTest(unittest.TestCase):
    def test_canonical_sha_defaults_and_lineage(self):
        a = ss.normalize_spec(spec())
        b = ss.normalize_spec(json.loads(json.dumps(spec())))
        self.assertEqual(a.spec_sha256, b.spec_sha256)
        doc = a.document()
        self.assertEqual(doc["cost_model"]["latency_bars"], 1)
        self.assertEqual(doc["sizing"]["mode"], "vol_target")
        tuned = spec(search=[{"path": "entry.forecast.min_edge_bps", "values": [1, 3, 5]}])
        self.assertNotEqual(ss.normalize_spec(tuned).spec_sha256, a.spec_sha256)
        self.assertEqual(ss.normalize_spec(tuned).lineage_sha256, a.lineage_sha256)
        other = spec(features=[{"id": "f0", "method": "lag1", "window": 8}])
        self.assertNotEqual(ss.normalize_spec(other).lineage_sha256, a.lineage_sha256)

    def test_refusals(self):
        for bad, code in ((spec(features=[{"id": "f0", "method": "eval", "window": 8}]), "UNKNOWN_METHOD"),
                          (spec(entry={"mode": "threshold", "side": "long", "conditions": []}), "BAD_CONDITIONS"),
                          (spec(extra=1), "UNKNOWN_FIELD"),
                          (spec(search=[{"path": "sizing.capital", "values": [1]}]), "BAD_SEARCH_PATH"),
                          (spec(features=[{"id": "f0", "method": "peer_mean", "window": 8}]), "METHOD_NEEDS_PEER")):
            with self.assertRaises(ss.SpecError) as ctx:
                ss.normalize_spec(bad)
            self.assertEqual(ctx.exception.code, code)

    def test_converters(self):
        series = ss.from_series_composition({"method": "series-composition-v1", "pattern": "lag1", "horizon_ms": 300000,
                                             "direction": 1, "parameters": {"timeframe": "5m", "method": "lag1",
                                                                            "window": 32}}, symbols=("BTCUSDT",))
        d = series.document()
        self.assertEqual((d["entry"]["mode"], d["data"]["timeframe"], d["features"][0]["method"]),
                         ("linear_forecast", "5m", "lag1"))
        self.assertEqual(d["source"]["kind"], "series-composition-v1")
        comb = ss.from_combinatorial({"method": "combinatorial-v1", "pattern": "p", "horizon_ms": 120000,
                                      "direction": -1, "parameters": {"tokens": ["regime=TREND", "agent=oi"]}})
        self.assertEqual((comb["entry"]["side"], comb["exit"]["max_holding_bars"]), ("short", 2))
        dsl = ss.from_geometry_dsl({"id": "lag1-revert", "timeframe": "5m", "window": 32, "direction": "short",
                                    "horizon_bars": 4, "when": [{"kind": "method", "method": "lag1", "region": None,
                                                                 "op": ">", "threshold": 0.8,
                                                                 "threshold_kind": "train_quantile"}]})
        self.assertEqual(dsl["entry"]["conditions"][0]["threshold_kind"], "train_quantile")
        with self.assertRaises(ss.SpecError):
            ss.from_geometry_dsl({"id": "r", "timeframe": "5m", "window": 32, "direction": "long", "horizon_bars": 1,
                                  "when": [{"kind": "region_distance", "region": 0, "op": "<", "threshold": 1,
                                            "threshold_kind": "value", "method": None}]})


class ProtocolTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.h = history()
        cls.result = ep.run_protocol(request(cls.h))

    def test_profitable_ar_process_is_a_candidate_and_authority_is_false(self):
        r = self.result
        self.assertEqual(r["verdict"], "OOS_RESEARCH_CANDIDATE", r["reasons"])
        self.assertGreater(r["oos"]["net_pnl"], 0)
        for k in ("trading_authorized", "execution_authority", "qualified"):
            self.assertIs(r[k], False)
        self.assertEqual(r["holdout"], {"state": "SEALED", "start_ms": r["window"]["holdout_start_ms"]})
        self.assertGreater(r["compute"]["cpu_seconds_per_evaluation"], 0)
        self.assertEqual(set(r["baselines"]), {"flat", "buy_and_hold_vol", "trend_ma_vol"})
        self.assertTrue(r["regimes"])
        self.assertEqual(r["attempts"]["configurations"], 2)
        self.assertGreaterEqual(r["attempts"]["search_attempts"], 8)  # 2 configs x 4 folds (+ final fit)

    def test_learning_export_covers_development_trades_without_holdout(self):
        rows=self.result['learning_samples']
        assert len(rows)==self.result['oos']['trades']
        assert all(t['signal_t']<=t['entry_t']<=t['exit_t']<self.result['window']['holdout_start_ms'] for t in rows)
        assert rows and all('f0' in t['entry_features'] for t in rows)

    def test_random_walk_is_not_a_candidate(self):
        r = ep.run_protocol(request(history(phi=0.0, seed=11)))
        self.assertIn(r["verdict"], ("REJECTED", "INSUFFICIENT_DATA"))

    def test_purge_and_embargo_bound_every_fold(self):
        r = self.result
        doc = ss.normalize_spec(spec()).document()
        purge = ep.purge_bars(doc)
        for f in r["folds"]:
            test_lo = f["test"][0]
            self.assertLessEqual(f["train"][1] + (purge + 1) * STEP5 + 8 * STEP5, test_lo)
            self.assertLessEqual(f["model"]["train_hi_ms"], f["train"][1])
        self.assertTrue(all(f["test"][1] < r["window"]["holdout_start_ms"] for f in r["folds"]))

    def test_perturbing_future_data_leaves_earlier_folds_unchanged(self):
        r = self.result
        cut = r["folds"][1]["test"][1] + STEP5          # after fold 2 ends
        h2 = copy.deepcopy(self.h)
        rng = random.Random(99)
        for row in h2["candles_1m"]:
            if row["open_time"] >= cut:
                k = math.exp(rng.gauss(0, 0.01))
                for f in ("open", "high", "low", "close"):
                    row[f] *= k
                row["high"] = max(row["high"], row["open"], row["close"])
                row["low"] = min(row["low"], row["open"], row["close"])
        r2 = ep.run_protocol(request(h2))
        for a, b in zip(r["folds"][:2], r2["folds"][:2]):
            self.assertEqual(a, b)
        self.assertNotEqual(r["folds"][3], r2["folds"][3])

    def test_holdout_is_sealed_and_planner_view_has_no_holdout_numbers(self):
        r = self.result
        hold = r["window"]["holdout_start_ms"]
        h2 = copy.deepcopy(self.h)
        for row in h2["candles_1m"]:
            if row["open_time"] >= hold:
                for f in ("open", "high", "low", "close"):
                    row[f] *= 2.0
        sealed = ep.run_protocol(request(h2))
        def strip(x):   # measured CPU time is the only non-deterministic field
            out = {k: v for k, v in x.items() if k != "compute"}
            out["attempt_ledger"] = [{k: v for k, v in a.items() if k != "cpu_seconds"} for a in x["attempt_ledger"]]
            return out
        self.assertEqual(strip(sealed), strip(r))   # holdout bars never touched
        revealed = ep.run_protocol(request(self.h, reveal_holdout=True))
        self.assertEqual(revealed["holdout"]["state"], "REVEALED")
        self.assertIn("metrics", revealed["holdout"])
        self.assertEqual({k: v for k, v in revealed["folds"][0].items()}, r["folds"][0])
        view = ep.planner_view(revealed)
        self.assertEqual(set(view["holdout"]), {"state", "start_ms"})
        self.assertEqual(view["verdict"], revealed["dev_verdict"])
        text = json.dumps(view)
        for key, value in revealed["holdout"]["metrics"].items():
            if isinstance(value, float) and value not in (0.0,):
                self.assertNotIn(json.dumps(value), text, key)

    def test_costs_reduce_pnl_monotonically(self):
        h = history(seed=5)
        pnl, costs = [], []
        for scale in (0.0, 1.0, 2.0, 4.0):
            s = spec(cost_model={"taker_fee_rate": 0.0002 * scale, "maker_fee_rate": 0.0001 * scale,
                                 "fallback_half_spread_bps": 0.5 * scale, "fallback_slippage_bps": 0.5 * scale,
                                 "funding": "assume", "assumed_funding_bps_per_8h": 1.0 * scale},
                     sizing={"mode": "fixed_fraction", "fraction": 1.0}, search=[])
            r = ep.run_protocol(request(h, s, protocol={"folds": 4, "min_trades": 10, "bootstrap": 50,
                                                        "ablations": False}))
            pnl.append(r["oos"]["net_pnl"])
            costs.append(r["oos"]["fees"] + r["oos"]["spread_cost"] + r["oos"]["slippage_cost"] + r["oos"]["funding"])
        self.assertEqual(pnl, sorted(pnl, reverse=True))
        self.assertEqual(costs, sorted(costs))
        self.assertEqual(costs[0], 0.0)

    def test_latency_book_and_funding_basis(self):
        h = history(seed=6, funding=0.0002)
        nb = len(h["candles_1m"]) // 5
        books = {"BTCUSDT": []}
        for b in range(0, nb, 1):
            t = h["start_ms"] + b * STEP5
            c = h["candles_1m"][b * 5]["open"]
            books["BTCUSDT"].append({"t": t, "bids": [[c * 0.9999, 0.5], [c * 0.9998, 5]],
                                     "asks": [[c * 1.0001, 0.5], [c * 1.0002, 5]]})
        s = spec(cost_model={"latency_bars": 2, "funding": "data"}, search=[], exit={"max_holding_bars": 24})
        r = ep.run_protocol(request(h, s, books=books, protocol={"folds": 4, "min_trades": 5, "bootstrap": 50,
                                                                 "ablations": False}))
        trades = r["trades_sample"]
        self.assertTrue(trades)
        for t in trades:
            self.assertEqual(t["entry_t"], t["signal_t"] + STEP5)   # signal at close, fill 2 bars later
            self.assertEqual(t["basis"]["spread"], "BOOK")
        flags = r["execution_assumptions"]
        self.assertEqual(flags["spread_assumed"], 0)
        self.assertGreater(flags["funding_from_data"], 0)
        self.assertEqual(flags["funding_assumed"], 0)

    def test_partial_fills_with_book_participation(self):
        book = {"t": 0, "bids": [[99.9, 1.0]], "asks": [[100.1, 1.0], [100.2, 1.0]]}
        cost = dict(ss.DEFAULT_COST_MODEL, max_book_participation=0.5)
        f = bar_market_fill(100.0, "buy", 5.0, book, cost)
        self.assertEqual(f["qty"], 1.0)
        self.assertEqual(f["basis"]["partial_fill"], "BOOK_PARTICIPATION")
        g = bar_market_fill(100.0, "buy", 1.0, None, ss.DEFAULT_COST_MODEL)
        self.assertEqual(g["basis"]["spread"], "ASSUMED_BOUNDED")
        self.assertAlmostEqual(g["price"], 100.0 * 1.0002 * 1.0001)

    def test_threshold_spec_baselines_and_ablations(self):
        s = {"name": "two", "data": {"timeframe": "5m"},
             "features": [{"id": "m", "method": "momentum", "window": 8},
                          {"id": "c", "method": "curvature_cycle", "window": 16}],
             "entry": {"mode": "threshold", "side": "long",
                       "conditions": [{"feature": "m", "op": ">", "threshold": 0.6, "threshold_kind": "train_quantile"},
                                      {"feature": "c", "op": ">", "threshold": 0.0, "threshold_kind": "value"}]},
             "exit": {"max_holding_bars": 2}, "cost_model": {"funding": "none"}}
        r = ep.run_protocol(request(history(nbars=1600, seed=8), s,
                                    protocol={"folds": 3, "min_trades": 5, "bootstrap": 50, "min_train_bars": 100}))
        names = [a["variant"] for a in r["ablations"]]
        self.assertIn("drop_condition_0:m", names)
        self.assertIn("drop_condition_1:c", names)
        self.assertTrue(any(n.startswith("replace:curvature_cycle->") for n in names))
        for a in r["ablations"]:
            self.assertAlmostEqual(a["marginal_sharpe_of_removed_link"], r["oos"]["sharpe_annual"] - a["sharpe_annual"])
        self.assertEqual(r["baselines"]["flat"]["sharpe_annual"], 0.0)

    def test_fold_jobs_aggregate_to_the_full_result(self):
        h = self.h
        nb = len(h["candles_1m"]) // 5
        jobs = []
        for k in range(1, 5):
            req = {"schema": "math.experiment.job.v1", "job_id": f"j{k}", "spec": spec(), "symbols": ["BTCUSDT"],
                   "evaluate": ["BTCUSDT"], "start_ms": h["start_ms"], "end_ms": h["end_ms"], "timeframe": "5m",
                   "protocol": {"folds": 4, "min_trades": 10, "bootstrap": 100, "fold_index": k},
                   "prior_attempts": 0}
            env = run_experiment_job(req, {"BTCUSDT": h})
            self.assertEqual(env["status"], "COMPLETED", env["error"])
            self.assertIs(env["metrics"]["partial"], True)
            jobs.append(env["metrics"])
        summary = ep.summarize_folds(jobs)
        self.assertEqual(summary["verdict"], self.result["verdict"])
        self.assertAlmostEqual(summary["oos"]["net_pnl"], self.result["oos"]["net_pnl"])
        self.assertEqual(summary["spa"], self.result["spa"])
        self.assertEqual(self.result["window"]["end_ms"], h["start_ms"] + (nb - 1) * STEP5)

    def test_run_experiment_cli(self):
        h = history(nbars=1200, seed=4)
        req = {"schema": "math.experiment.job.v1", "job_id": "cli-1", "spec": spec(), "symbols": ["BTCUSDT"],
               "evaluate": ["BTCUSDT"], "start_ms": h["start_ms"], "end_ms": h["end_ms"], "timeframe": "5m",
               "protocol": {"folds": 2, "min_trades": 5, "bootstrap": 50, "fold_index": 1}, "prior_attempts": 3}
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "history").mkdir()
            enc = lambda v: json.dumps(v, sort_keys=True, separators=(",", ":")).encode()
            (tmp / "request.json").write_bytes(enc(req))
            (tmp / "history" / "BTCUSDT.json").write_bytes(enc(h))
            env = dict(os.environ, PYTHONPATH=os.pathsep.join(sys.path))
            done = subprocess.run([sys.executable, "-m", "math_backtest", "run-experiment", "--request",
                                   str(tmp / "request.json"), "--history-dir", str(tmp / "history"), "--result",
                                   str(tmp / "result.json")], env=env, capture_output=True, timeout=300)
            self.assertEqual(done.returncode, 0, done.stderr)
            out = json.loads((tmp / "result.json").read_bytes())
        self.assertEqual(out["schema"], "math.experiment.job.result.v1")
        self.assertEqual(out["status"], "COMPLETED")
        self.assertIs(out["execution_authority"], False)

    def test_live_decision_with_frozen_model(self):
        r = self.result
        fm = r["final_model"]
        bars = []
        h = self.h
        for b in range(200):
            rows = h["candles_1m"][b * 5:(b + 1) * 5]
            bars.append([rows[0]["open_time"], rows[0]["open"], max(x["high"] for x in rows),
                         min(x["low"] for x in rows), rows[-1]["close"], 5.0])
        out = ep.live_decision(spec(), fm, bars)
        self.assertIn(out["action"], ("ENTER", "NONE"))
        held = ep.live_decision(spec(), fm, bars, position={"dir": 1, "entry_t": bars[-1][0]})
        self.assertEqual(held["action"], "EXIT")
        self.assertIs(held["trading_authorized"], False)


class StatisticsTest(unittest.TestCase):
    def test_dsr_reproduces_bailey_lopez_de_prado_example(self):
        sr, var = 2.5 / math.sqrt(250), 0.5 / 250
        sr0 = ps.expected_max_sharpe(100, var)
        self.assertAlmostEqual(sr0, 0.1132, places=4)
        self.assertAlmostEqual(ps.probabilistic_sharpe(sr, sr0, 1250, -3, 10), 0.9004, places=3)

    def test_dsr_with_one_trial_is_psr_against_zero(self):
        rng = random.Random(1)
        xs = [rng.gauss(0.05, 1) for _ in range(500)]
        d = ps.deflated_sharpe(xs, 1)
        self.assertEqual(d["expected_max_sharpe"], 0.0)
        self.assertAlmostEqual(d["deflated_sharpe_ratio"], d["psr_zero"])
        more = ps.deflated_sharpe(xs, 1000, d["sr_variance"])
        self.assertLess(more["deflated_sharpe_ratio"], d["deflated_sharpe_ratio"])

    def test_spa_under_the_null_is_not_significant_at_the_nominal_rate(self):
        rng = random.Random(7)
        rejections, sims = 0, 40
        for s in range(sims):
            cands = [[rng.gauss(0, 1) for _ in range(150)] for _ in range(4)]
            out = ps.spa_test(cands, [0.0] * 150, bootstrap=150, seed=s)
            self.assertLessEqual(out["spa_p_lower"], out["spa_p_value"] + 1e-12)
            self.assertLessEqual(out["spa_p_value"], out["spa_p_upper"] + 1e-12)
            rejections += out["spa_p_value"] <= 0.05
        self.assertLessEqual(rejections / sims, 0.125)

    def test_spa_detects_a_real_edge(self):
        rng = random.Random(3)
        cands = [[rng.gauss(0, 1) for _ in range(400)] for _ in range(3)] + [[rng.gauss(0.4, 1) for _ in range(400)]]
        out = ps.spa_test(cands, [0.0] * 400, bootstrap=200, seed=1)
        self.assertLess(out["spa_p_value"], 0.05)
        self.assertLess(out["rc_p_value"], 0.05)
        self.assertEqual(out["best_candidate"], 3)

    def test_optional_cross_check_against_arch(self):
        try:
            from arch.bootstrap import SPA  # noqa: F401
            import numpy as np
        except ImportError:
            self.skipTest("arch not installed")
        rng = random.Random(5)
        cands = [[rng.gauss(0.02 * k, 1) for _ in range(300)] for k in range(3)]
        ours = ps.spa_test(cands, [0.0] * 300, bootstrap=1000, seed=2)
        losses = -np.array(cands).T
        spa = SPA(np.zeros(300), losses, reps=1000, block_size=int(ours["mean_block"]), seed=2)
        spa.compute()
        self.assertAlmostEqual(ours["spa_p_value"], float(spa.pvalues["consistent"]), delta=0.08)


class ParityTest(unittest.TestCase):
    def test_market_fill_price_matches_paper_engine_arithmetic(self):
        from decimal import Decimal as D
        book = ([(D("99.9"), D("1")), (D("99.8"), D("2"))], [(D("100.1"), D("1")), (D("100.3"), D("2"))])
        price, basis = market_fill_price(D("100.05"), "buy", D("2"), book, D("2"))
        self.assertEqual((price, basis), (D("100.05") + (D("100.2") - D("100.1")), "book_depth"))
        price, basis = market_fill_price(D("100"), "sell", D("1"), None, D("2"))
        self.assertEqual((price, basis), (D("99.98"), "fallback_bps"))


if __name__ == "__main__":
    unittest.main()


class ServiceRouteTest(unittest.TestCase):
    def test_experiment_routes_hide_holdout_unless_revealed(self):
        import math_service
        for route in ("/math/v1/research/experiment", "/math/v1/research/strategy-spec",
                      "/math/v1/research/experiment/summarize", "/math/v1/research/forward/decision"):
            self.assertIn(route, math_service.ROUTES)
            self.assertIn(route, math_service.LIMITS)
        h = history(nbars=1500, seed=9)
        sealed = math_service.ROUTES["/math/v1/research/experiment"](request(h))
        self.assertEqual(set(sealed["holdout"]), {"state", "start_ms"})
        revealed = math_service.ROUTES["/math/v1/research/experiment"](request(h, reveal_holdout=True))
        self.assertEqual(revealed["holdout"]["state"], "REVEALED")
        self.assertIn("metrics", revealed["holdout"])
        out = math_service.ROUTES["/math/v1/research/strategy-spec"](
            {"schema": "math.strategy.spec.request.v1",
             "hypothesis": {"method": "series-composition-v1",
                            "definition": {"method": "series-composition-v1", "pattern": "lag1",
                                           "horizon_ms": 300000, "direction": 1,
                                           "parameters": {"timeframe": "5m", "method": "lag1", "window": 32}}},
             "symbols": ["BTCUSDT"]})
        self.assertEqual(out["spec"]["source"]["kind"], "series-composition-v1")
        self.assertIs(out["trading_authorized"], False)
        with self.assertRaises(ValueError):
            math_service.ROUTES["/math/v1/research/strategy-spec"]({"schema": "math.strategy.spec.request.v1",
                                                                    "spec": {"name": "x"}})
