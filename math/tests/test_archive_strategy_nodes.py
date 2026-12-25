"""Archive-data wiring for research strategies: the DerivativesSeries source
(funding / OI / long-short ratio as chain features, as-of the bar close, no
look-ahead), the new volatility / tape nodes, the quiet-minute trade tape and
the per-minute Bybit trade aggregation used by ``scripts/run_archive_strategies.py``."""
import gzip
import io
import csv
import math
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "research_methods"))
sys.path.insert(0, str(HERE.parent / "scripts"))

from test_experiment_protocol import history, request, spec  # noqa: E402
from helpers import method_at, method_series  # noqa: E402

from math_backtest.market_store import load_market_history  # noqa: E402
from math_backtest.research import experiment_protocol as ep  # noqa: E402
from math_backtest.research import strategy_spec as ss  # noqa: E402
from math_research_methods import typesys as T  # noqa: E402
from math_research_methods.inputs import build_sources, derivatives_asof  # noqa: E402

H = 3_600_000


def drow(**kw):
    base = {f: None for f in T.DERIVATIVE_FIELDS}
    base.update(kw)
    return base


class DerivativeNodesTest(unittest.TestCase):
    def test_funding_oi_and_long_short_values(self):
        rows = [drow(funding_rate=1e-4 * k, open_interest=1000.0 * (1 + 0.01 * k), long_short_ratio=1.0 + 0.1 * k)
                for k in range(10)]
        self.assertAlmostEqual(method_at("deriv.funding_rate", [rows]), 9.0)
        self.assertAlmostEqual(method_at("deriv.oi_change", [rows], window=4),
                               (math.log(1.09) - math.log(1.05)) * 1e4)
        self.assertAlmostEqual(method_at("deriv.long_short_log", [rows]), math.log(1.9))
        z = method_at("deriv.funding_zscore", [rows], window=8)
        xs = [1e-4 * k for k in range(2, 10)]
        m = sum(xs) / 8
        sd = math.sqrt(sum((x - m) ** 2 for x in xs) / 8)
        self.assertAlmostEqual(z, (xs[-1] - m) / sd)
        # missing field in the window -> not available, never interpolated
        gap = rows[:9] + [drow(funding_rate=1e-4)]
        self.assertIsNone(method_at("deriv.oi_change", [gap], window=4))

    def test_oi_price_divergence_sign(self):
        up, down = [5.0] * 4, [-5.0] * 4
        rising = [drow(open_interest=100.0 + k) for k in range(5)]
        falling = [drow(open_interest=100.0 - k) for k in range(5)]
        self.assertGreater(method_at("deriv.oi_price_divergence", [rising, [0.0] + up], window=4), 0)
        self.assertLess(method_at("deriv.oi_price_divergence", [falling, [0.0] + up], window=4), 0)
        self.assertGreater(method_at("deriv.oi_price_divergence", [falling, [0.0] + down], window=4), 0)
        self.assertLess(method_at("deriv.oi_price_divergence", [rising, [0.0] + down], window=4), 0)
        self.assertEqual(method_at("deriv.oi_price_divergence", [rising, [0.0] * 5], window=4), 0.0)

    def test_asof_uses_only_observations_strictly_before_the_close(self):
        step = 900_000
        times = [0, step, 2 * step]
        rows = {"funding_rate": [(step, 0.01)],                          # stamped exactly at bar 0's close
                "open_interest": [(10, 5.0), (step + 1, 6.0)]}
        out = derivatives_asof(times, step, rows)
        self.assertIsNone(out[0]["funding_rate"])                        # not known at bar 0's close
        self.assertEqual(out[0]["open_interest"], 5.0)
        self.assertEqual(out[1]["funding_rate"], 0.01)
        self.assertEqual(out[1]["open_interest"], 6.0)
        # staleness: OI older than its bound is gone, funding (8h) stays current
        late = derivatives_asof([0, 40 * 60_000], 60_000, {"open_interest": [(0, 5.0)], "funding_rate": [(0, 1e-4)]})
        self.assertIsNone(late[1]["open_interest"])
        self.assertEqual(late[1]["funding_rate"], 1e-4)
        self.assertEqual(derivatives_asof([0], 60_000, {}), [None])


class VolatilityAndTapeNodesTest(unittest.TestCase):
    def test_compression_ratio_and_range_breakout(self):
        wide = [(100.0, 102.0, 98.0, 100.0)] * 20
        narrow = [(100.0, 100.2, 99.8, 100.0)] * 4
        bars = wide + narrow + [(100.0, 100.2, 99.8, 100.0)]
        r = method_at("vol.compression_ratio", [bars], short=4, long=24)
        self.assertLess(r, 0.5)
        breakout = wide[-5:] + [(100.0, 103.0, 100.0, 102.5)]
        self.assertAlmostEqual(method_at("vol.range_breakout", [breakout], window=5), (102.5 - 102.0) / 102.5 * 1e4)
        breakdown = wide[-5:] + [(100.0, 100.0, 97.0, 97.5)]
        self.assertLess(method_at("vol.range_breakout", [breakdown], window=5), 0)
        self.assertEqual(method_at("vol.range_breakout", [wide[-6:]], window=5), 0.0)
        # the current bar's own range never enters its compression measure
        spike = wide + narrow + [(100.0, 150.0, 60.0, 100.0)]
        self.assertAlmostEqual(method_at("vol.compression_ratio", [spike], short=4, long=24), r)

    def test_cvd_divergence_and_activity_ratio(self):
        absorbed = [(10.0, 1.0, 50)] * 8                  # heavy taker buying
        flat_rets = [1.0, -1.0] * 4                      # the price went nowhere
        self.assertAlmostEqual(method_at("micro.cvd_divergence", [absorbed, flat_rets], window=8), 9 / 11)
        follows = [8.0, 12.0] * 4                         # the price followed the buying
        self.assertLess(method_at("micro.cvd_divergence", [absorbed, follows], window=8), 0.5)
        tape = [(1.0, 1.0, 10)] * 20 + [(1.0, 1.0, 40)] * 4
        self.assertAlmostEqual(method_at("micro.activity_ratio", [tape], short=4, long=24), 40 / ((200 + 160) / 24))

    def test_new_nodes_pass_the_qualification_gate(self):
        from math_research_methods import default_registry
        reg = default_registry()
        for name in ("deriv.funding_rate", "deriv.funding_zscore", "deriv.oi_change", "deriv.oi_price_divergence",
                     "deriv.long_short_log", "deriv.long_short_zscore", "vol.compression_ratio",
                     "vol.range_breakout", "micro.cvd_divergence", "micro.activity_ratio"):
            self.assertEqual(reg.status(name), "QUALIFIED", name)
            self.assertIn("causality", reg.qualification(name).checks)


def deriv_history(nbars=2400, oi_at_close=False):
    h = history(nbars=nbars, funding=1e-4)
    start = h["start_ms"]
    rows = {r["open_time"]: r for r in h["derivatives"]}
    for k in range(nbars):                                      # one OI snapshot per 5m bar
        t = start + k * 300_000 + (300_000 if oi_at_close else 120_000)
        rows.setdefault(t, {"open_time": t})["open_interest"] = 1e6 * (1 + 0.001 * math.sin(k / 7))
        rows[t]["long_short_buy_ratio"], rows[t]["long_short_sell_ratio"] = 0.6, 0.4
    h["derivatives"] = [rows[t] for t in sorted(rows) if t <= h["end_ms"]]
    return h


class DerivativeWiringTest(unittest.TestCase):
    def deriv_spec(self, funding=True):
        s = spec(features=[{"id": "f0", "chain": [{"method": "deriv.oi_change", "params": {"window": 4}}]}])
        s["data"] = {"timeframe": "5m", "requires": {"funding": funding}}
        return s

    def test_spec_needs_stored_derivatives(self):
        with self.assertRaises(ss.SpecError) as exc:
            ss.normalize_spec(self.deriv_spec(funding=False))
        self.assertEqual(exc.exception.code, "CHAIN_REFUSED")
        doc = ss.normalize_spec(self.deriv_spec()).document()
        self.assertEqual(doc["features"][0]["chain"][0]["method"], "deriv.oi_change")
        # specs without derivative chains keep their hashes
        self.assertEqual(ss.normalize_spec(spec()).spec_sha256, ss.normalize_spec(spec()).spec_sha256)

    def test_protocol_feeds_derivatives_to_chain_features(self):
        h = deriv_history()
        out = ep.run_protocol(request(h, self.deriv_spec()))
        self.assertIn(out["verdict"], ep.VERDICTS)
        self.assertFalse(out["trading_authorized"])
        _, doc, _, datas, _ = ep.load_request(request(h, self.deriv_spec()))
        values = ep.feature_values(datas[0], doc, "f0")
        self.assertGreater(sum(v is not None for v in values), len(values) // 2)

    def test_snapshot_at_the_bar_close_is_not_used_for_that_bar(self):
        # Every OI snapshot is stamped exactly at a 5m close: bar k sees the
        # snapshot of close k (its own open), never the one at its close.
        h = deriv_history(nbars=400, oi_at_close=True)
        _, doc, _, datas, _ = ep.load_request(request(h, self.deriv_spec(), protocol={"min_trades": 1}))
        d = datas[0]
        src = ep.chain_sources(d, None)["DerivativesSeries"][1]
        for i in (10, 50, 100):
            close = d.t[i] + d.step
            k = (close - h["start_ms"]) // 300_000 - 2         # snapshot stamped at the previous close
            expected = 1e6 * (1 + 0.001 * math.sin(k / 7))
            self.assertAlmostEqual(src[i]["open_interest"], expected)
        built = build_sources(h, "5m")["sources"][T.DERIVATIVES_SERIES][1]
        self.assertTrue(any(v is not None for v in built))


class QuietTapeTest(unittest.TestCase):
    def test_verified_quiet_minute_completes_a_tape_bar(self):
        h = history(nbars=12)
        h["schema"] = "math.backtest.market-history.v2"
        h["trade_aggregates_1m"] = [{"open_time": r["open_time"], "buy_volume": 1.0, "sell_volume": 2.0,
                                     "trade_count": 3} for r in h["candles_1m"]]
        quiet_t = h["candles_1m"][7]["open_time"]                  # bar 1, minute 2
        prev = h["candles_1m"][6]["close"]
        h["candles_1m"][7] = {"open_time": quiet_t, "open": prev, "high": prev, "low": prev, "close": prev,
                              "volume": 0, "quiet": True, "quality": "QUIET"}
        h["trade_aggregates_1m"] = [r for r in h["trade_aggregates_1m"] if r["open_time"] != quiet_t]
        missing_t = h["candles_1m"][12]["open_time"]                # bar 2, an unexplained missing minute
        h["trade_aggregates_1m"] = [r for r in h["trade_aggregates_1m"] if r["open_time"] != missing_t]
        store = load_market_history(h)
        tape = ep.trade_tape(store, "BTCUSDT", 300_000, h["start_ms"], h["end_ms"] + 60_000)
        self.assertEqual(tape[h["start_ms"] + 300_000], (4.0, 8.0, 12))
        self.assertNotIn(h["start_ms"] + 600_000, tape)
        built = build_sources(h, "5m")["sources"][T.TRADE_TAPE][1]
        self.assertEqual(built[1], (4.0, 8.0, 12))
        self.assertIsNone(built[2])


class BybitAggregationTest(unittest.TestCase):
    CSV = ("timestamp,symbol,side,size,price,tickDirection,trdMatchID,grossValue,homeNotional,foreignNotional,RPI\n"
           "60.5,BTCUSDT,Buy,2,50000,PlusTick,a,0,2,100000,0\n"
           "60.6,BTCUSDT,Sell,0.5,49990,MinusTick,b,0,0.5,24995,1\n"
           "60.6,BTCUSDT,Sell,0.5,49990,MinusTick,b,0,0.5,24995,1\n"      # duplicate id
           "61.0,BTCUSDT,Buy,0,49995,ZeroPlusTick,c,0,0,0,0\n"            # zero size skipped
           "120.0,BTCUSDT,Buy,1,50010,PlusTick,d,0,1,50010,0\n")

    def test_minutes_match_grid_rules_and_keep_discarded_fields(self):
        import archive_data as A
        rows, profile = A.aggregate_bybit_rows(csv.DictReader(io.StringIO(self.CSV)), "BTCUSDT")
        self.assertEqual([r["t"] for r in rows], [60_000, 120_000])
        m = rows[0]
        self.assertEqual((m["open"], m["high"], m["low"], m["close"]), (50000.0, 50000.0, 49990.0, 49990.0))
        self.assertEqual((m["buy_volume"], m["sell_volume"], m["trade_count"]), (2.0, 0.5, 2))
        self.assertEqual((m["large_count"], m["large_buy_volume"]), (1, 2.0))     # 100k notional >= 100k
        self.assertEqual((m["rpi_count"], m["rpi_volume"]), (1, 0.5))
        self.assertAlmostEqual(m["turnover"], 2 * 50000 + 0.5 * 49990)
        self.assertEqual(profile, [[49990.0, 0.0, 0.5], [50000.0, 2.0, 0.0], [50010.0, 1.0, 0.0]])
        bad = ("timestamp,symbol,side,size,price,trdMatchID\n60.5,BTCUSDT,Buy,1,50000,x\n"
               "60.5,BTCUSDT,Buy,2,50000,x\n")                                # same id, different trade
        with self.assertRaises(ValueError):
            A.aggregate_bybit_rows(csv.DictReader(io.StringIO(bad)), "BTCUSDT")


if __name__ == "__main__":
    unittest.main()
