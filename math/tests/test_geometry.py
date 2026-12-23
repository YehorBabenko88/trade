"""math_geometry: known shapes, SSA rank, Takens lag/dimension, causality,
bounds, refusals, and the service routes (background windows, cache, slots)."""
import copy
import math
import random
import threading
import time
import unittest

import math_service
from math_geometry import GeometryError, analyze, analysis, algebraic, embedding, shapes, ssa, topology
from math_geometry.jobs import GeometryJobs
from math_geometry.linalg import symmetric_eigen

from test_math_service import _Server

MINUTE = 60_000
END = 1_767_700_000_000 // MINUTE * MINUTE


def history(n=240, end=END, seed=7, flow=True):
    rng = random.Random(seed)
    price, candles, aggregates = 100.0, [], []
    for i in range(n):
        t = end - (n - 1 - i) * MINUTE
        o = price
        price *= math.exp(0.002 * math.sin(i / 7) + rng.gauss(0, 0.0015))
        c = price
        h = max(o, c) * (1 + abs(rng.gauss(0, 0.0005)))
        lo = min(o, c) * (1 - abs(rng.gauss(0, 0.0005)))
        candles.append({"open_time": t, "open": repr(o), "high": repr(h), "low": repr(lo),
                        "close": repr(c), "volume": repr(rng.uniform(1, 10))})
        if flow:
            aggregates.append({"open_time": t, "buy_volume": repr(rng.uniform(0, 5)),
                               "sell_volume": repr(rng.uniform(0, 5)), "trade_count": 3})
    return {"schema": "math.backtest.market-history.v1", "symbol": "BTCUSDT",
            "start_ms": end - (n - 1) * MINUTE, "end_ms": end, "candles_1m": candles,
            "trade_aggregates_1m": aggregates, "derivatives": []}


def request(doc, **extra):
    return {"schema": "math.geometry.analyze.v1", "history": doc, **extra}


def without_timing(result):
    out = dict(result)
    out.pop("compute_ms", None)
    return out


def lorenz_x(n, dt=0.01, every=2, burn=2000):
    s, out = [1.0, 1.0, 1.0], []

    def f(v):
        a, b, c = v
        return [10 * (b - a), a * (28 - c) - b, a * b - 8 / 3 * c]

    for i in range(burn + n * every):
        k1 = f(s)
        k2 = f([s[j] + dt / 2 * k1[j] for j in range(3)])
        k3 = f([s[j] + dt / 2 * k2[j] for j in range(3)])
        k4 = f([s[j] + dt * k3[j] for j in range(3)])
        s = [s[j] + dt / 6 * (k1[j] + 2 * k2[j] + 2 * k3[j] + k4[j]) for j in range(3)]
        if i >= burn and (i - burn) % every == 0:
            out.append(s[0])
    return out


def zscore(x):
    m = sum(x) / len(x)
    sd = math.sqrt(sum((v - m) ** 2 for v in x) / len(x))
    return [(v - m) / sd for v in x]


class LinearAlgebraTests(unittest.TestCase):
    def test_symmetric_eigen_reconstructs(self):
        rng = random.Random(1)
        for n in (1, 2, 7, 30):
            a = [[0.0] * n for _ in range(n)]
            for i in range(n):
                for j in range(i, n):
                    a[i][j] = a[j][i] = rng.gauss(0, 1)
            values, vectors = symmetric_eigen(a)
            self.assertEqual(values, sorted(values))
            for lam, v in zip(values, vectors):
                for i in range(n):
                    self.assertAlmostEqual(sum(a[i][j] * v[j] for j in range(n)), lam * v[i], places=10)
                self.assertAlmostEqual(sum(c * c for c in v), 1.0, places=12)


class AlgebraicFitTests(unittest.TestCase):
    def test_quiet_minutes_from_grid_are_accepted(self):
        doc = history()
        for i in (100, 101):  # Grid's flat, flagged candles for minutes without trades
            prev = doc["candles_1m"][i - 1]["close"]
            doc["candles_1m"][i].update(open=prev, high=prev, low=prev, close=prev, volume="0", quiet=True)
        result = analyze(request(doc))
        self.assertEqual(result["status"], analyze(request(history()))["status"])
        self.assertIn("embedding", result)

    def test_noisy_circle_is_recovered_as_degree_two(self):
        rng = random.Random(1)
        pts = []
        for _ in range(200):
            t = rng.uniform(0, 2 * math.pi)
            pts.append([1 + 2 * math.cos(t) + rng.gauss(0, 0.01), -1 + 2 * math.sin(t) + rng.gauss(0, 0.01)])
        fit = algebraic.fit_implicit(pts, 4)
        self.assertEqual(fit["degree"], 2)
        self.assertEqual(fit["degree_selection"], "HOLDOUT_SAMPSON_RMS")
        self.assertEqual([c["degree"] for c in fit["candidates"]], [1, 2, 3, 4])
        conic = shapes.conic_summary(fit)
        self.assertEqual(conic["type"], "ELLIPSE")
        self.assertAlmostEqual(conic["centre"][0], 1, delta=0.01)
        self.assertAlmostEqual(conic["centre"][1], -1, delta=0.01)
        for axis in conic["semi_axes"]:
            self.assertAlmostEqual(axis, 2, delta=0.02)
        # Points of the true circle lie on the zero set (geometric distance).
        scale = fit["normalisation"]["scale"]
        self.assertLess(fit["sampson_rms"] * scale, 0.02)
        # The zero set drawn by marching squares is the circle.
        segments = algebraic.zero_set_2d(fit, pts)
        self.assertGreater(len(segments), 40)
        for seg in segments:
            for x, y in (seg[:2], seg[2:]):
                self.assertAlmostEqual(math.hypot(x - 1, y + 1), 2, delta=0.03)

    def test_noisy_rotated_ellipse(self):
        rng = random.Random(2)
        a, b, th = 3.0, 1.0, math.radians(30)
        pts = []
        for _ in range(200):
            t = rng.uniform(0, 2 * math.pi)
            u, v = a * math.cos(t), b * math.sin(t)
            pts.append([0.5 + u * math.cos(th) - v * math.sin(th) + rng.gauss(0, 0.01),
                        2 + u * math.sin(th) + v * math.cos(th) + rng.gauss(0, 0.01)])
        fit = algebraic.fit_implicit(pts, 4)
        conic = shapes.conic_summary(fit)
        self.assertEqual((fit["degree"], conic["type"]), (2, "ELLIPSE"))
        self.assertAlmostEqual(conic["semi_axes"][0], 3, delta=0.03)
        self.assertAlmostEqual(conic["semi_axes"][1], 1, delta=0.03)
        self.assertAlmostEqual(conic["angle_degrees"], 30, delta=1.0)
        self.assertAlmostEqual(conic["centre"][0], 0.5, delta=0.02)

    def test_exact_variety_has_numerical_nullity(self):
        # Points exactly on the unit sphere: degree 2 has a one-dimensional null space.
        rng = random.Random(3)
        pts = []
        for _ in range(150):
            v = [rng.gauss(0, 1) for _ in range(3)]
            r = math.sqrt(sum(c * c for c in v))
            pts.append([c / r for c in v])
        fit = algebraic.fit_implicit(pts, 2)
        self.assertEqual((fit["degree"], fit["nullity"]), (2, 1))
        self.assertLess(fit["algebraic_residual_rms"], 1e-9)
        mesh = algebraic.zero_set_3d(fit, pts, cells=10)
        self.assertGreater(len(mesh["triangles"]), 100)
        for p in mesh["vertices"]:
            self.assertAlmostEqual(math.sqrt(sum(c * c for c in p)), 1.0, delta=0.05)

    def test_degree_is_chosen_out_of_sample_not_in_sample(self):
        # Pure noise: higher degrees always fit the training points better,
        # but held-out distance does not reward them.
        rng = random.Random(4)
        pts = [[rng.gauss(0, 1), rng.gauss(0, 1)] for _ in range(160)]
        fit = algebraic.fit_implicit(pts, 4)
        train = [c["train_sampson_median"] for c in fit["candidates"]]
        best = min(c["holdout_sampson_rms"] for c in fit["candidates"])
        chosen = next(c for c in fit["candidates"] if c["degree"] == fit["degree"])
        self.assertLessEqual(chosen["holdout_sampson_rms"], best * algebraic.DEGREE_SLACK + 1e-12)
        # The lowest degree within the slack wins, whatever the in-sample ranking.
        for c in fit["candidates"]:
            if c["degree"] < fit["degree"]:
                self.assertGreater(c["holdout_sampson_rms"], best * algebraic.DEGREE_SLACK)
        self.assertEqual(len(train), 4)


class SpectralTests(unittest.TestCase):
    def test_two_sinusoids_have_rank_four_and_a_recurrence(self):
        x = [math.sin(2 * math.pi * i / 12) + 0.6 * math.cos(2 * math.pi * i / 31 + 0.3) for i in range(200)]
        result = ssa.analyze(x)
        self.assertEqual(result["rank_gap"], 4)
        self.assertEqual(result["rank_energy"]["energy_99"], 4)
        self.assertLess(result["singular_values"][4], 1e-6 * result["singular_values"][0])
        self.assertLess(result["recurrence"]["holdout_residual_rel"], 1e-8)
        rng = random.Random(2)
        noisy = [v + rng.gauss(0, 0.05) for v in x]
        self.assertEqual(ssa.analyze(noisy)["rank_gap"], 4)

    def test_linear_trend_has_rank_two_and_exponential_rank_one(self):
        self.assertEqual(ssa.analyze([0.5 + 0.01 * i for i in range(120)])["rank_gap"], 2)
        self.assertEqual(ssa.analyze([1.01 ** i for i in range(120)])["rank_gap"], 1)

    def test_refuses_bad_window(self):
        with self.assertRaises(GeometryError):
            ssa.analyze([1.0] * 10, L=8)


class EmbeddingTests(unittest.TestCase):
    def test_sine_lag_and_dimension(self):
        x = [math.sin(2 * math.pi * i / 40) for i in range(240)]
        tau, method, ami, acf = embedding.choose_lag(x, 24)
        # Decorrelation below 1/e: 40 * acos(1/e) / (2 pi) = 7.6 -> 8.
        self.assertEqual((tau, method), (8, "ACF_BELOW_1_OVER_E"))
        self.assertEqual(len(ami), 25)
        fractions, _ = embedding.false_nearest_neighbours(x, tau, 5)
        self.assertEqual(embedding.choose_dimension(fractions)[0], 2)

    def test_lorenz_lag_and_dimension(self):
        x = zscore(lorenz_x(480))   # dt_sample = 0.02
        tau, method, _, _ = embedding.choose_lag(x, 32)
        self.assertTrue(8 <= tau <= 18, tau)
        tau_ami, method_ami, _, _ = embedding.choose_lag(x, 32, "ami")
        # Literature: first AMI minimum near 0.16-0.2 time units.
        self.assertEqual(method_ami, "AMI_FIRST_MINIMUM")
        self.assertTrue(6 <= tau_ami <= 12, tau_ami)
        fractions, _ = embedding.false_nearest_neighbours(x, tau, 6)
        self.assertEqual(embedding.choose_dimension(fractions)[0], 3)

    def test_delay_points_use_only_past_values(self):
        x = list(range(20))
        pts, idx = embedding.delay_points(x, 3, 3)
        self.assertEqual(pts[0], [6, 3, 0])
        self.assertEqual(pts[-1], [19, 16, 13])
        self.assertEqual(idx[-1], 19)


class ShapeAndTopologyTests(unittest.TestCase):
    def test_circle_through_points_and_hull(self):
        pts = [[0.5 + 0.3 * math.cos(t), 0.4 + 0.3 * math.sin(t)] for t in (0.1, 1.0, 2.2, 3.5, 4.4, 5.9)]
        circle = shapes.fit_circle(pts)
        self.assertAlmostEqual(circle["radius"], 0.3, places=9)
        self.assertLess(circle["residual_rms"], 1e-9)
        hull = shapes.convex_hull([[0, 0], [1, 0], [1, 1], [0, 1], [0.5, 0.5]])
        self.assertEqual(len(hull), 4)
        self.assertAlmostEqual(shapes.polygon_area(hull), 1.0)

    def test_swings_are_confirmed_only_after_order_closes(self):
        closes = [1, 2, 3, 2, 1, 2, 3, 4, 5, 6]
        self.assertEqual(shapes.swings(closes, 2), [(2, "high"), (4, "low")])
        # The newest max (index 9) is never a swing: it is not confirmed yet.
        self.assertNotIn(9, [i for i, _ in shapes.swings(closes, 2)])

    def test_rips_sees_one_loop_on_a_circle(self):
        circle = [[math.cos(2 * math.pi * k / 120), math.sin(2 * math.pi * k / 120), 0.0] for k in range(120)]
        result = topology.rips(circle)
        self.assertEqual(result["landmarks"], topology.MAX_LANDMARKS)
        self.assertGreater(result["h1"][0]["persistence"], 1.0)
        self.assertGreater(result["h1_max_persistence_rel"], 0.5)
        rng = random.Random(9)
        blob = [[rng.gauss(0, 1) for _ in range(3)] for _ in range(120)]
        self.assertLess(topology.rips(blob)["h1_max_persistence_rel"], 0.3)


class AnalyzeTests(unittest.TestCase):
    def test_result_is_labelled_research_only(self):
        result = analyze(request(history()))
        self.assertEqual(result["status"], "OK")
        for key, value in analysis.LABELS.items():
            self.assertEqual(result[key], value)
        self.assertEqual(result["label"], "RESEARCH_DIAGNOSTIC")
        self.assertFalse(result["execution_authority"])
        self.assertEqual(len(result["embedding"]["points"][0]), 3)
        self.assertEqual(result["window"]["points"], 120)
        self.assertTrue(result["volume_surface"]["has_delta"])
        self.assertIn("mesh", result["algebraic"]["surface3d"])
        self.assertLessEqual(max(result["embedding"]["times"]), END)

    def test_causal_no_lookahead(self):
        doc = history()
        end = END - 60 * MINUTE
        base = analyze(request(doc, end_ms=end))
        future = copy.deepcopy(doc)
        for row in future["candles_1m"]:
            if row["open_time"] > end:
                for k in ("open", "high", "low", "close"):
                    row[k] = repr(float(row[k]) * 3.0)
                row["volume"] = "999"
        for row in future["trade_aggregates_1m"]:
            if row["open_time"] > end:
                row["buy_volume"] = "777"
        # Also drop the whole future tail from a second variant.
        cut = copy.deepcopy(doc)
        cut["candles_1m"] = [r for r in cut["candles_1m"] if r["open_time"] <= end]
        cut["trade_aggregates_1m"] = [r for r in cut["trade_aggregates_1m"] if r["open_time"] <= end]
        for variant in (future, cut):
            self.assertEqual(without_timing(analyze(request(variant, end_ms=end))), without_timing(base))
        # A change at or before the window end does change the result.
        past = copy.deepcopy(doc)
        row = next(r for r in past["candles_1m"] if r["open_time"] == end)
        row["close"] = row["high"] = repr(float(row["high"]) * 1.05)
        self.assertNotEqual(analyze(request(past, end_ms=end))["input_sha256"], base["input_sha256"])

    def test_insufficient_and_flat_windows(self):
        doc = history()
        doc["candles_1m"] = doc["candles_1m"][::2]
        self.assertEqual(analyze(request(doc))["status"], "INSUFFICIENT_DATA")
        flat = history()
        for row in flat["candles_1m"]:
            row.update(open="100", high="100", low="100", close="100")
        self.assertEqual(analyze(request(flat))["status"], "FLAT_WINDOW")
        # A few missing minutes are forward-filled from the previous close and reported.
        gappy = history()
        del gappy["candles_1m"][-5]
        result = analyze(request(gappy))
        self.assertEqual((result["status"], result["window"]["filled_minutes"]), ("OK", 1))

    def test_refusals(self):
        doc = history()
        bad = [
            {"schema": "x", "history": doc},
            request(doc, params={"window": 481}),
            request(doc, params={"window": 47}),
            request(doc, params={"max_degree": 5}),
            request(doc, params={"surface_degree": 4}),
            request(doc, params={"window": 120.0}),
            request(doc, params={"series": "price"}),
            request(doc, params={"lag_rule": "magic"}),
            request(doc, params={"unknown": 1}),
            request(doc, end_ms=END + MINUTE),
            request(doc, end_ms=END - 1),
            request(doc, background={"windows": 61}),
            request(doc, extra=1),
            request({**doc, "schema": "other"}),
            request({**doc, "candles_1m": [{"open_time": END, "open": "NaN"}]}),
        ]
        for item in bad:
            with self.assertRaises(GeometryError):
                analyze(item)
        big = history(n=analysis.MAX_HISTORY_ROWS + 1, flow=False)
        with self.assertRaises(GeometryError) as caught:
            analyze(request(big))
        self.assertEqual(caught.exception.code, "HISTORY_TOO_LARGE")

    def test_largest_allowed_call_is_bounded_in_time(self):
        doc = history(n=analysis.MAX_HISTORY_ROWS)
        params = {"window": 480, "max_degree": 4, "surface_degree": 3, "max_lag": 32, "max_dim": 6}
        started = time.perf_counter()
        result = analyze(request(doc, params=params))
        elapsed = time.perf_counter() - started
        self.assertEqual(result["status"], "OK")
        # Well under a second on a developer machine; generous for CI.
        self.assertLess(elapsed, 2.0, elapsed)


class JobsTests(unittest.TestCase):
    def test_background_windows_are_cached_and_causal(self):
        doc = history()
        params = analysis.params_of({"window": 120})
        jobs = GeometryJobs()
        prepared = analysis.prepare(doc)
        result, hit = jobs.analyze(prepared, END, params)
        self.assertFalse(hit)
        self.assertTrue(jobs.analyze(prepared, END, params)[1])
        queued = jobs.submit(prepared, END, params, 5, 10)
        self.assertEqual(queued["queued"], 5)
        self.assertTrue(jobs.drain())
        self.assertEqual(jobs.available("BTCUSDT", params), [END - k * 10 * MINUTE for k in range(5, -1, -1)])
        earlier = jobs.lookup("BTCUSDT", params, END - 30 * MINUTE)
        direct = analysis.analyze_window(analysis.window_input(prepared, END - 30 * MINUTE, 120), params)
        self.assertEqual(without_timing(earlier), without_timing(direct))
        # Changed input for the same key is recomputed, not served stale.
        changed = copy.deepcopy(doc)
        changed["candles_1m"][-1]["close"] = changed["candles_1m"][-1]["high"]
        result2, hit2 = jobs.analyze(analysis.prepare(changed), END, params)
        self.assertFalse(hit2)
        self.assertNotEqual(result2["input_sha256"], result["input_sha256"])
        # Resubmitting the same windows queues nothing.
        self.assertEqual(jobs.submit(prepared, END, params, 5, 10)["queued"], 0)

    def test_worker_waits_for_a_heavy_slot(self):
        slot = threading.BoundedSemaphore(1)
        jobs = GeometryJobs(slots=lambda: slot)
        prepared = analysis.prepare(history())
        params = analysis.params_of({})
        self.assertTrue(slot.acquire(timeout=1))
        jobs.submit(prepared, END, params, 2, 5)
        time.sleep(0.3)
        self.assertEqual(jobs.available("BTCUSDT", params), [])
        slot.release()
        self.assertTrue(jobs.drain())
        self.assertEqual(len(jobs.available("BTCUSDT", params)), 2)


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.saved = math_service._GEOMETRY_JOBS
        math_service._GEOMETRY_JOBS = None

    def tearDown(self):
        math_service._GEOMETRY_JOBS = self.saved

    def test_analyze_and_results_routes(self):
        doc = history()
        with _Server() as s:
            status, body = s.request("POST", "/math/v1/geometry/analyze",
                                     request(doc, background={"windows": 4, "step_minutes": 5}))
            self.assertEqual(status, 200, body)
            self.assertEqual((body["schema"], body["cache"], body["label"]),
                             ("math.geometry.analyze.result.v1", "MISS", "RESEARCH_DIAGNOSTIC"))
            self.assertFalse(body["execution_authority"])
            self.assertEqual(body["result"]["status"], "OK")
            self.assertEqual(body["background"]["queued"], 4)
            self.assertTrue(math_service.geometry_jobs().drain())
            query = {"schema": "math.geometry.results.v1", "symbol": "BTCUSDT", "end_ms": END - 10 * MINUTE}
            status, cached = s.request("POST", "/math/v1/geometry/results", query)
            self.assertEqual((status, cached["state"]), (200, "READY"))
            self.assertEqual(cached["result"]["end_ms"], END - 10 * MINUTE)
            self.assertEqual(len(cached["available"]), 5)
            status, missing = s.request("POST", "/math/v1/geometry/results", {**query, "end_ms": END - 7 * MINUTE})
            self.assertEqual((status, missing["state"], missing["result"]), (200, "MISSING", None))
            status, again = s.request("POST", "/math/v1/geometry/analyze", request(doc))
            self.assertEqual((status, again["cache"]), (200, "HIT"))
            for bad in ({**query, "end_ms": 5}, {**query, "symbol": ""}, {**query, "extra": 1},
                        {**query, "params": {"window": 9999}}):
                self.assertEqual(s.request("POST", "/math/v1/geometry/results", bad)[0], 400)
            status, refused = s.request("POST", "/math/v1/geometry/analyze", request(doc, params={"window": 481}))
            self.assertEqual(status, 400)
            self.assertTrue(refused["reason"].startswith("PARAM_OUT_OF_RANGE"))

    def test_analyze_route_is_heavy(self):
        self.assertIn("/math/v1/geometry/analyze", math_service.HEAVY_ROUTES)
        slots, wait = math_service._HEAVY_SLOTS, math_service.HEAVY_WAIT_SECONDS
        math_service._HEAVY_SLOTS = threading.BoundedSemaphore(1)
        math_service.HEAVY_WAIT_SECONDS = 0.05
        try:
            with _Server() as s:
                self.assertTrue(math_service._HEAVY_SLOTS.acquire(timeout=1))
                status, body = s.request("POST", "/math/v1/geometry/analyze", request(history()))
                self.assertEqual((status, body["reason"]), (503, "MATH_BUSY"))
                # The cache read is light and still answers.
                status, _ = s.request("POST", "/math/v1/geometry/results",
                                      {"schema": "math.geometry.results.v1", "symbol": "BTCUSDT"})
                self.assertEqual(status, 200)
                math_service._HEAVY_SLOTS.release()
        finally:
            math_service._HEAVY_SLOTS, math_service.HEAVY_WAIT_SECONDS = slots, wait


if __name__ == "__main__":
    unittest.main()
