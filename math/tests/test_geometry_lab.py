"""Research lab: region operations, causality, bounds, the hypothesis DSL
validator, the hypothesis test discipline, local fantasizing and the routes."""
import copy
import math
import random
import unittest

import math_service
from math_geometry import GeometryError
from math_geometry import hypothesis as hyp
from math_geometry import lab

from test_math_service import _Server

MINUTE = 60_000
T0 = 1_767_000_000_000 // (60 * MINUTE) * (60 * MINUTE)


def series(closes, symbol="BTCUSDT", tf="1m", start=T0, skip=()):
    step = lab.STEPS[tf]
    bars = []
    for i, c in enumerate(closes):
        if i in skip:
            continue
        bars.append([start + i * step, c, c * 1.0005, c * 0.9995, c, 1.0])
    return {"schema": lab.SERIES_SCHEMA, "symbol": symbol, "timeframe": tf, "bars": bars}


def walk(n, seed, sd=0.001, start_price=100.0):
    rng = random.Random(seed)
    price, out = start_price, []
    for _ in range(n):
        price *= math.exp(rng.gauss(0, sd))
        out.append(price)
    return out


def region(times, end=None, points=None, point_times=None, symbol="BTCUSDT", tf="1m", mode="trajectory"):
    out = {"schema": lab.REGION_SCHEMA, "id": "r" + str(times[0] % 100000), "source_mode": mode,
           "symbol": symbol, "timeframe": tf, "window_end_ms": end if end is not None else times[-1],
           "open_times": list(times)}
    if points is not None:
        out["points"] = points
    if point_times is not None:
        out["point_times"] = point_times
    return out


def compose(regions, series_list, ops):
    return lab.compose({"schema": lab.COMPOSE_SCHEMA, "regions": regions, "series": series_list, "ops": ops})


def minutes(a, b):
    return [T0 + i * MINUTE for i in range(a, b)]


class RegionOpsTests(unittest.TestCase):
    def test_union_and_intersection_by_time(self):
        s = series(walk(300, 1))
        r1, r2 = region(minutes(10, 40)), region(minutes(30, 60))
        out = compose([r1, r2], [s], [{"op": "union", "regions": [0, 1]},
                                      {"op": "intersection", "regions": [0, 1]}])
        union, inter = out["results"]
        self.assertEqual(union["count"], 50)
        self.assertEqual(union["segments"], [[T0 + 10 * MINUTE, T0 + 59 * MINUTE]])
        self.assertEqual(inter["count"], 10)
        self.assertEqual(inter["region"]["open_times"], minutes(30, 40))
        self.assertEqual(inter["region"]["source_mode"], "derived")
        # The derived region is a valid region again.
        lab.parse_region(inter["region"])
        disjoint = compose([region(minutes(0, 5)), region(minutes(50, 55))], [s],
                           [{"op": "intersection", "regions": [0, 1]}])["results"][0]
        self.assertEqual((disjoint["count"], disjoint["status"]), (0, "EMPTY"))
        self.assertEqual(out["label"], "RESEARCH_DIAGNOSTIC")
        for key in ("execution_authority", "trading_authorized", "qualified", "readiness_input"):
            self.assertIs(out[key], False)

    def test_overlay_recovers_a_known_affine_transform(self):
        rng = random.Random(3)
        a = [[rng.uniform(-1, 1), rng.uniform(-1, 1), rng.uniform(-1, 1)] for _ in range(80)]
        M = [[1.2, 0.3, -0.1], [-0.4, 0.9, 0.2], [0.05, -0.3, 1.5]]
        t = [0.5, -1.0, 2.0]
        b = [[sum(p[i] * M[i][d] for i in range(3)) + t[d] for d in range(3)] for p in a]
        times = minutes(0, 80)
        r1 = region(times, points=a, point_times=times)
        r2 = region(times, points=b, point_times=times)
        res = compose([r1, r2], [series(walk(100, 2))],
                      [{"op": "overlay", "regions": [0, 1], "align": "time", "model": "affine"}])["results"][0]
        self.assertEqual(res["status"], "OK")
        for i in range(3):
            for d in range(3):
                self.assertAlmostEqual(res["transform"]["matrix"][i][d], M[i][d], places=4)
            self.assertAlmostEqual(res["transform"]["translation"][i], t[i], places=4)
        self.assertLess(res["rms_error"], 1e-5)
        self.assertGreater(res["correlation"], 0.9999)

    def test_overlay_similarity_recovers_rotation_and_scale(self):
        rng = random.Random(4)
        a = [[rng.uniform(-1, 1), rng.uniform(-1, 1), rng.uniform(-1, 1)] for _ in range(40)]
        th = 0.7
        R = [[math.cos(th), -math.sin(th), 0], [math.sin(th), math.cos(th), 0], [0, 0, 1]]
        b = [[2.0 * sum(R[i][j] * p[j] for j in range(3)) + [1, 2, 3][i] for i in range(3)] for p in a]
        res = compose([region(minutes(0, 40), points=a), region(minutes(0, 40), points=b)], [],
                      [{"op": "overlay", "regions": [0, 1], "align": "shape", "model": "similarity"}])["results"][0]
        self.assertAlmostEqual(res["transform"]["scale"], 2.0, places=4)
        for i in range(3):
            for j in range(3):
                self.assertAlmostEqual(res["transform"]["rotation"][i][j], R[i][j], places=4)
        self.assertLess(res["rms_error"], 1e-5)

    def test_similarity_search_finds_a_planted_shape(self):
        closes = walk(2400, 11, sd=0.0004)
        shape = [math.sin(k / 4) * 0.02 + 0.01 * (k / 40) for k in range(40)]

        def plant(at):
            base = closes[at - 1]
            for k, v in enumerate(shape):
                closes[at + k] = base * math.exp(v)
            # Continue the walk from the planted end.
            ratio = closes[at + 39] / closes[at + 40]
            for j in range(at + 40, len(closes)):
                closes[j] *= ratio
        plant(900)
        plant(2300)
        s = series(closes)
        r = region(minutes(2300, 2340))
        res = compose([r], [s], [{"op": "similar", "region": 0, "horizon": 5, "top": 5}])["results"][0]
        self.assertEqual(res["status"], "OK")
        best = res["matches"][0]
        self.assertEqual(best["end_ms"], T0 + 939 * MINUTE)
        self.assertLess(best["distance"], 0.05)
        self.assertGreater(res["matches"][1]["distance"], best["distance"])
        self.assertEqual(res["forward"]["count"], 5)
        self.assertGreater(res["baseline"]["count"], 1000)
        # Causal: every match ends before the region starts and its outcome is known by its close.
        for m in res["matches"]:
            self.assertLess(m["end_ms"], r["open_times"][0])
            self.assertLessEqual(m["outcome_close_ms"], res["as_of_ms"])

    def test_transfer_to_methods_and_another_timeframe(self):
        closes = [100 * math.exp(0.01 * math.sin(i / 6) + 0.0002 * i) for i in range(600)]
        s1 = series(closes)
        s5 = series([closes[i] for i in range(0, 600, 5)], tf="5m")
        r = region(minutes(300, 420))
        ops = [{"op": "transfer", "region": 0, "method": m} for m in lab.TRANSFER_METHODS if m != "composition"]
        ops.append({"op": "transfer", "region": 0, "method": "composition", "composition_method": "lag1"})
        ops = ops[:lab.MAX_OPS]
        out = compose([r], [s1, s5], ops)
        by = {x["method"]: x for x in out["results"]}
        self.assertEqual(by["stats"]["bars"], 120)
        self.assertEqual(by["ssa"]["status"], "OK")
        self.assertLessEqual(by["ssa"]["value"]["rank_gap"], 4)
        self.assertEqual(by["algebraic"]["status"], "OK")
        self.assertEqual(by["composition"]["status"], "OK")
        self.assertGreater(by["composition"]["value"], 0.5)  # smooth sine: strong lag-1 dependence
        five = compose([r], [s1, s5], [{"op": "transfer", "region": 0, "method": "stats", "series": 1}])["results"][0]
        self.assertEqual((five["timeframe"], five["bars"]), ("5m", 24))
        short = compose([region(minutes(300, 303))], [s1], [{"op": "transfer", "region": 0, "method": "ssa"}])
        self.assertEqual(short["results"][0]["status"], "INSUFFICIENT_DATA")


class CausalityAndBoundsTests(unittest.TestCase):
    def test_changing_future_data_leaves_results_unchanged(self):
        closes = walk(1500, 5)
        s = series(closes)
        r = region(minutes(1000, 1060), points=[[i / 60, math.sin(i), 0] for i in range(60)],
                   point_times=minutes(1000, 1060))
        r2 = region(minutes(900, 960), points=[[i / 60, math.cos(i), 1] for i in range(60)],
                    point_times=minutes(900, 960))
        ops = [{"op": "similar", "region": 0, "horizon": 3, "top": 8},
               {"op": "transfer", "region": 0, "method": "ssa"},
               {"op": "transfer", "region": 0, "method": "composition", "composition_method": "trend_shape"},
               {"op": "overlay", "regions": [0, 1], "align": "shape", "model": "affine"},
               {"op": "union", "regions": [0, 1]}]
        before = compose([r, r2], [s], ops)
        future = copy.deepcopy(s)
        for bar in future["bars"]:
            if bar[0] > T0 + 1059 * MINUTE:
                bar[1:5] = [x * 3.7 for x in bar[1:5]]
        future["bars"] = future["bars"][:1300] + future["bars"][1350:]
        self.assertEqual(compose([r, r2], [future], ops), before)
        # Hypothesis tests as of a fixed time are equally blind to later bars.
        h = {"id": "h1", "title": "t", "rationale": "r", "timeframe": "1m", "window": 16, "direction": "long",
             "horizon_bars": 2, "when": [{"kind": "method", "method": "lag1", "region": None, "op": ">",
                                          "threshold": 0.5, "threshold_kind": "train_quantile"}]}
        req = {"schema": hyp.TEST_SCHEMA, "hypotheses": [h], "series": [s], "symbol": "BTCUSDT",
               "regions": [r], "as_of_ms": T0 + 1060 * MINUTE}
        self.assertEqual(hyp.run_hypothesis_test(req), hyp.run_hypothesis_test({**req, "series": [future]}))

    def test_bounds_and_typed_refusals(self):
        s = series(walk(50, 1))
        r = region(minutes(0, 20))
        too_many = [{"op": "union", "regions": [0, 0]}] * (lab.MAX_OPS + 1)
        cases = [
            ({"schema": "x"}, "INVALID_COMPOSE_REQUEST"),
            ({"schema": lab.COMPOSE_SCHEMA, "regions": [r], "series": [s], "ops": too_many}, "INVALID_OPS"),
            ({"schema": lab.COMPOSE_SCHEMA, "regions": [r], "series": [s], "ops": [{"op": "rm -rf"}]}, "UNKNOWN_OP"),
            ({"schema": lab.COMPOSE_SCHEMA, "regions": [r], "series": [s],
              "ops": [{"op": "transfer", "region": 0, "method": "eval"}]}, "UNKNOWN_METHOD"),
            ({"schema": lab.COMPOSE_SCHEMA, "regions": [r], "series": [s],
              "ops": [{"op": "transfer", "region": 3, "method": "ssa"}]}, "UNKNOWN_REGION"),
            ({"schema": lab.COMPOSE_SCHEMA, "regions": [r], "series": [s],
              "ops": [{"op": "similar", "region": 0, "horizon": 999}]}, "PARAM_OUT_OF_RANGE"),
            ({"schema": lab.COMPOSE_SCHEMA, "regions": [r] * (lab.MAX_REGIONS + 1), "series": [s],
              "ops": [{"op": "union", "regions": [0, 1]}]}, "INVALID_REGIONS"),
            ({"schema": lab.COMPOSE_SCHEMA, "regions": [{**r, "open_times": [T0 + 30 * MINUTE]}],
              "series": [s], "ops": [{"op": "union", "regions": [0, 0]}]}, "INVALID_REGION"),
            ({"schema": lab.COMPOSE_SCHEMA, "regions": [{**r, "points": [[0, 0]] * 513}], "series": [s],
              "ops": [{"op": "union", "regions": [0, 0]}]}, "REGION_TOO_LARGE"),
            ({"schema": lab.COMPOSE_SCHEMA, "regions": [r],
              "series": [{**s, "bars": s["bars"] * 0 + [[T0, 1, 1, 1, 1, 1]] * (lab.MAX_SERIES_BARS + 1)}],
              "ops": [{"op": "union", "regions": [0, 0]}]}, "SERIES_TOO_LARGE"),
            ({"schema": lab.COMPOSE_SCHEMA, "regions": [r], "series": [{**s, "bars": [[T0, 1, 1, 1, float("nan"), 1]]}],
              "ops": [{"op": "union", "regions": [0, 0]}]}, "INVALID_SERIES"),
            ({"schema": lab.COMPOSE_SCHEMA, "regions": [r], "series": [s, s],
              "ops": [{"op": "union", "regions": [0, 0]}]}, "DUPLICATE_SERIES"),
        ]
        for request, code in cases:
            with self.assertRaises(GeometryError, msg=code) as ctx:
                lab.compose(request)
            self.assertEqual(ctx.exception.code, code)

    def test_compose_is_deterministic(self):
        s = series(walk(800, 9))
        r = region(minutes(700, 760))
        ops = [{"op": "similar", "region": 0}, {"op": "transfer", "region": 0, "method": "topology"}]
        self.assertEqual(compose([r], [s], ops), compose([r], [s], ops))


def good(**kw):
    h = {"id": "h-1", "title": "Lag one reverts", "rationale": "Positive autocorrelation persists.",
         "timeframe": "5m", "window": 32, "direction": "long", "horizon_bars": 4,
         "when": [{"kind": "method", "method": "lag1", "region": None, "op": ">", "threshold": 0.8,
                   "threshold_kind": "train_quantile"}]}
    h.update(kw)
    return h


class DslTests(unittest.TestCase):
    def reasons(self, items, regions=1, peer=False):
        return [r["reason"] for r in hyp.validate_reply({"summary": "", "notes": "", "hypotheses": items},
                                                        regions, peer)["rejected"]]

    def test_accepts_a_valid_hypothesis(self):
        out = hyp.validate_reply({"summary": "s", "notes": "n", "hypotheses": [good()]}, 1, False)
        self.assertEqual(len(out["accepted"]), 1)
        self.assertEqual(out["rejected"], [])

    def test_rejects_unknown_methods_and_code_like_strings(self):
        clause = good()["when"][0]
        cases = [
            good(when=[{**clause, "method": "magic_alpha"}]),
            good(when=[{**clause, "method": "__import__('os').system('x')"}]),
            good(when=[{**clause, "method": "eval(1)"}]),
            good(title="import os; os.system('rm -rf /')"),
            good(rationale="use `lambda x: x` here"),
            good(id="h1; drop table"),
            good(when=[{**clause, "kind": "python", "method": None}]),
            good(when=[{**clause, "method": "peer_correlation"}]),
            good(when=[{**clause, "kind": "region_distance", "method": None, "region": 5}]),
            good(when=[{**clause, "op": "=="}]),
            good(horizon_bars=500),
            {**good(), "code": "print(1)"},
        ]
        self.assertEqual(self.reasons(cases[:6]) + self.reasons(cases[6:]),
                         ["UNKNOWN_METHOD", "CODE_LIKE_STRING", "CODE_LIKE_STRING", "CODE_LIKE_STRING",
                          "CODE_LIKE_STRING", "BAD_ID", "UNKNOWN_FEATURE_KIND", "METHOD_NEEDS_PEER",
                          "UNKNOWN_REGION", "BAD_OPERATOR", "OUT_OF_RANGE", "UNKNOWN_FIELD"])
        with self.assertRaises(GeometryError):
            hyp.validate_reply("not json", 1, False)
        with self.assertRaises(GeometryError):
            hyp.validate_reply({"hypotheses": [], "exec": "x"}, 1, False)
        many = self.reasons([good(id=f"h{i}") for i in range(hyp.MAX_HYPOTHESES + 2)])
        self.assertEqual(many, ["TOO_MANY_HYPOTHESES"] * 2)

    def test_reply_schema_lists_only_catalog_methods(self):
        schema = hyp.reply_schema()
        enum = schema["properties"]["hypotheses"]["items"]["properties"]["when"]["items"]["properties"]["method"]["enum"]
        self.assertIn("lag1", enum)
        self.assertNotIn("shape", enum)
        self.assertIn(None, enum)

    def test_brief_builds_a_bounded_prompt(self):
        r = region(minutes(0, 60))
        out = hyp.brief({"schema": hyp.BRIEF_SCHEMA, "regions": [r], "question": "Что дальше?",
                         "results": [{"op": "similar", "matches": list(range(100))}]})
        self.assertIn("region 0", out["prompt_markdown"])
        self.assertIn("`lag1`", out["prompt_markdown"])
        self.assertIn("… 88 more", out["prompt_markdown"])
        self.assertEqual(out["label"], "RESEARCH_DIAGNOSTIC")
        self.assertLess(len(out["prompt_markdown"]), 40_000)


class HypothesisDisciplineTests(unittest.TestCase):
    def test_random_hypotheses_on_random_walks_are_not_promoted(self):
        keys = [m["key"] for m in hyp.catalog() if not m["needs_peer"]]
        rng = random.Random(42)
        promoted = 0
        for seed in range(6):
            s = series(walk(1000, 100 + seed), tf="5m")
            hyps = []
            for k in range(hyp.MAX_HYPOTHESES):
                hyps.append(good(id=f"h{k}", timeframe="5m", window=rng.choice([8, 16, 32]),
                                 direction=rng.choice(["long", "short"]), horizon_bars=rng.choice([1, 2, 4]),
                                 when=[{"kind": "method", "method": rng.choice(keys), "region": None,
                                        "op": rng.choice([">", "<"]), "threshold": rng.choice([0.2, 0.5, 0.8]),
                                        "threshold_kind": "train_quantile"}]))
            out = hyp.run_hypothesis_test({"schema": hyp.TEST_SCHEMA, "hypotheses": hyps, "series": [s],
                                           "symbol": "BTCUSDT", "cost_bps": 1.0})
            self.assertEqual(out["trial_count"], hyp.MAX_HYPOTHESES)
            for res in out["results"]:
                self.assertIn(res["status"], ("NO_PREDICTIVE_EVIDENCE", "INSUFFICIENT_DATA"))
                promoted += res["status"] == "OOS_RESEARCH_CANDIDATE"
            for key in ("qualified", "trading_authorized", "execution_authority"):
                self.assertIs(out[key], False)
        self.assertEqual(promoted, 0)

    def test_a_real_pattern_passes_and_prior_tests_tighten_the_correction(self):
        # Returns strongly negatively autocorrelated at lag 1: after a weak
        # window (low momentum) the next return tends to be positive.
        rng = random.Random(7)
        closes, price = [], 100.0
        prev = 0.0
        for i in range(2000):
            r = -0.8 * prev + rng.gauss(0, 0.0008)
            price *= math.exp(r)
            prev = r
            closes.append(price)
        s = series(closes, tf="1m")
        h = good(id="revert", timeframe="1m", window=8, direction="long", horizon_bars=1,
                 when=[{"kind": "method", "method": "momentum", "region": None, "op": "<", "threshold": 0.3,
                        "threshold_kind": "train_quantile"}])
        out = hyp.run_hypothesis_test({"schema": hyp.TEST_SCHEMA, "hypotheses": [h], "series": [s],
                                       "symbol": "BTCUSDT", "cost_bps": 0.0})
        res = out["results"][0]
        self.assertIn("training", res)
        self.assertEqual(res["selection_basis"], "VALIDATION_GATE_THEN_TEST")
        self.assertEqual(res["embargo_rows"], 9)
        # A genuine, strong effect can pass every screen, and still only as research.
        self.assertEqual(res["status"], "OOS_RESEARCH_CANDIDATE", res["reasons"])
        for key in ("qualified", "trading_authorized", "execution_authority"):
            self.assertIs(out[key], False)
        heavy = hyp.run_hypothesis_test({"schema": hyp.TEST_SCHEMA, "hypotheses": [h], "series": [s],
                                         "symbol": "BTCUSDT", "cost_bps": 0.0, "prior_tests": 1000})
        self.assertEqual(heavy["trial_count"], 1001)
        self.assertGreaterEqual(heavy["results"][0]["corrected_p_value"], res["corrected_p_value"])

    def test_region_spans_are_excluded_and_regions_must_be_known(self):
        s = series(walk(1200, 3))
        r = region(minutes(1100, 1150))
        h = good(id="near", timeframe="1m", window=16, horizon_bars=2,
                 when=[{"kind": "region_distance", "method": None, "region": 0, "op": "<", "threshold": 0.2,
                        "threshold_kind": "train_quantile"}])
        out = hyp.run_hypothesis_test({"schema": hyp.TEST_SCHEMA, "hypotheses": [h], "series": [s],
                                       "symbol": "BTCUSDT", "regions": [r]})
        self.assertIn(out["results"][0]["status"], ("NO_PREDICTIVE_EVIDENCE", "INSUFFICIENT_DATA"))
        with self.assertRaises(GeometryError) as ctx:
            hyp.run_hypothesis_test({"schema": hyp.TEST_SCHEMA, "hypotheses": [h], "series": [s],
                                     "symbol": "BTCUSDT", "regions": [r], "as_of_ms": T0 + 1000 * MINUTE})
        self.assertEqual(ctx.exception.code, "REGION_AFTER_AS_OF")
        with self.assertRaises(GeometryError) as ctx:
            hyp.run_hypothesis_test({"schema": hyp.TEST_SCHEMA, "series": [s], "symbol": "BTCUSDT",
                                     "hypotheses": [good(when=[{**h["when"][0], "method": "os.system"}])]})
        self.assertEqual(ctx.exception.code, "INVALID_HYPOTHESIS")

    def test_fantasize_is_bounded_and_selects_on_validation(self):
        s = series(walk(1000, 21), tf="5m")
        r = region([T0 + i * 300_000 for i in range(900, 940)], tf="5m")
        out = hyp.fantasize({"schema": hyp.FANTASIZE_SCHEMA, "series": [s], "symbol": "BTCUSDT",
                             "regions": [r], "region": 0, "timeframe": "5m", "window": 16, "horizons": [2]})
        self.assertLessEqual(out["planned_hypotheses"], hyp.FANTASY_LIMIT)
        self.assertLessEqual(out["tested_hypotheses"], hyp.FANTASY_TESTED)
        self.assertEqual(out["trial_count"], out["planned_hypotheses"])
        self.assertEqual(out["selection_basis"], "VALIDATION_ONLY")
        for res in out["results"]:
            self.assertNotEqual(res["status"], "OOS_RESEARCH_CANDIDATE")
            hyp.validate_hypothesis(res["hypothesis"], 1, False)
        self.assertTrue(out["leaderboard"])


class RouteTests(unittest.TestCase):
    def test_routes_answer_and_refuse(self):
        s = series(walk(400, 1))
        r = region(minutes(300, 360))
        self.assertIn("/math/v1/geometry/compose", math_service.HEAVY_ROUTES)
        self.assertIn("/math/v1/geometry/hypothesis/test", math_service.HEAVY_ROUTES)
        self.assertIn("/math/v1/geometry/fantasize", math_service.HEAVY_ROUTES)
        with _Server() as srv:
            status, body = srv.request("POST", "/math/v1/geometry/compose", {
                "schema": lab.COMPOSE_SCHEMA, "regions": [r], "series": [s],
                "ops": [{"op": "similar", "region": 0, "horizon": 2, "top": 3}]})
            self.assertEqual(status, 200, body)
            self.assertEqual(body["schema"], lab.COMPOSE_RESULT)
            status, body = srv.request("POST", "/math/v1/geometry/compose", {"schema": lab.COMPOSE_SCHEMA,
                                                                              "regions": [r], "ops": []})
            self.assertEqual(status, 400)
            self.assertTrue(body["reason"].startswith("INVALID_OPS"))
            status, body = srv.request("POST", "/math/v1/geometry/hypothesis/validate", {
                "schema": hyp.VALIDATE_SCHEMA, "region_count": 1,
                "reply": {"summary": "", "notes": "", "hypotheses": [good(), good(id="x", title="eval(1)")]}})
            self.assertEqual(status, 200, body)
            self.assertEqual((len(body["accepted"]), body["rejected"][0]["reason"]), (1, "CODE_LIKE_STRING"))
            status, body = srv.request("POST", "/math/v1/geometry/lab/brief",
                                       {"schema": hyp.BRIEF_SCHEMA, "regions": [r]})
            self.assertEqual(status, 200, body)
            self.assertIn("prompt_markdown", body)
            status, body = srv.request("POST", "/math/v1/geometry/compose", {"schema": lab.COMPOSE_SCHEMA},
                                       token="x" * 40)
            self.assertEqual(status, 401)


if __name__ == "__main__":
    unittest.main()
