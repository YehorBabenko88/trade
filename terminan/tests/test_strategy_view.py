"""«Стратегии на графике»: trades of every source in one shape, their statistics, and the read-only routes."""
import json
import math
import statistics
import unittest
from pathlib import Path
from unittest import mock

from terminan import data, strategy_view as sv
from terminan.server import STATIC_FILES
from test_data import FakeGrid, terminan_server

FIXTURE = Path(__file__).parent / "fixtures" / "strategy_view_fixture.json"
DOC = json.loads(FIXTURE.read_text(encoding="utf-8"))
H, DAY = 3_600_000, 86_400_000


def approx_equal(test, a, b, path="$"):
    if isinstance(a, float) or isinstance(b, float):
        test.assertTrue(isinstance(a, (int, float)) and isinstance(b, (int, float)), path)
        test.assertAlmostEqual(a, b, places=9, msg=path)
    elif isinstance(a, dict):
        test.assertEqual(sorted(a), sorted(b), path)
        for k in a:
            approx_equal(test, a[k], b[k], f"{path}.{k}")
    elif isinstance(a, list):
        test.assertEqual(len(a), len(b), path)
        for i, (x, y) in enumerate(zip(a, b)):
            approx_equal(test, x, y, f"{path}[{i}]")
    else:
        test.assertEqual(a, b, path)


class StatisticsByHand(unittest.TestCase):
    """Three trades of 100 $ with 0.11 $ fees: +1.89 (TP), -1.11 (SL), +0.39 (time)."""

    def setUp(self):
        self.trades = sv.assign_regimes([sv.journal_trade(r) for r in DOC["raw_journal_trades"]])
        self.st = sv.statistics(self.trades)

    def test_pnl_win_rate_and_profit_factor(self):
        st = self.st
        self.assertEqual((st["unit"], st["trades"], st["open"]), ("USDT", 3, 0))
        self.assertAlmostEqual(st["total"], 1.89 - 1.11 + 0.39)
        self.assertAlmostEqual(st["avg"], 1.17 / 3)
        self.assertAlmostEqual(st["median"], 0.39)
        self.assertAlmostEqual(st["win_rate"], 2 / 3)
        self.assertAlmostEqual(st["profit_factor"], (1.89 + 0.39) / 1.11)
        self.assertAlmostEqual(st["fees"], 0.33)

    def test_drawdown_follows_the_order_of_exits(self):
        # equity after each exit: 1.89, 0.78, 1.17 -> the peak 1.89 falls to 0.78
        self.assertAlmostEqual(self.st["max_drawdown"], 1.11)
        self.assertEqual([round(p["equity"], 9) for p in self.st["equity"]], [1.89, 0.78, 1.17])
        self.assertEqual([round(p["drawdown"], 9) for p in self.st["equity"]], [0.0, 1.11, 0.72])  # 1.17 is still under the peak

    def test_sharpe_daily_over_every_calendar_day_and_per_trade(self):
        # exits on 2025-01-06, 2025-01-07 and 2025-02-03: 29 calendar days, 26 of them without exits
        days = [1.89, -1.11] + [0.0] * 26 + [0.39]
        mean = sum(days) / 29
        sd = math.sqrt(sum((d - mean) ** 2 for d in days) / 28)
        self.assertAlmostEqual(self.st["sharpe_daily_annualized"], mean / sd * math.sqrt(365))
        # per trade in %: 1.89, -1.11, 0.39 -> mean 0.39, sample sd 1.5
        self.assertAlmostEqual(self.st["sharpe_per_trade"], 0.39 / 1.5)

    def test_holding_exits_breakdowns_and_take_profit_check(self):
        st = self.st
        self.assertEqual(st["avg_holding_ms"], (2 + 1.5 + 4) / 3 * H)
        self.assertEqual(st["median_holding_ms"], 2 * H)
        self.assertEqual({k: v["trades"] for k, v in st["exits"].items()}, {"TP": 1, "SL": 1, "TIMEOUT": 1})
        self.assertEqual([(r["key"], r["trades"], round(r["pnl"], 9)) for r in st["by_month"]],
                         [("2025-01", 2, 0.78), ("2025-02", 1, 0.39)])
        self.assertEqual([(r["key"], round(r["pnl"], 9)) for r in st["by_hour"]], [(9, -1.11), (10, 1.89), (14, 0.39)])
        self.assertEqual([(r["key"], r["trades"]) for r in st["by_regime"]], [(None, 3)])
        # TP aims: +2 % - 0.11 % = 1.89 %; 1 % - 0.11 % = 0.89 % twice: two take profits below 1 % net
        self.assertEqual((st["tp_check"]["known"], st["tp_check"]["below_target"]), (3, 2))
        self.assertAlmostEqual(st["tp_check"]["min_tp_net_pct"], 0.89)

    def test_normalized_trade(self):
        t = [x for x in self.trades if x["exit_reason"] == "TP"][0]
        self.assertAlmostEqual(t["notional"], 100.0)
        self.assertAlmostEqual(t["qty"], 1.0)
        self.assertAlmostEqual(t["net_pct"], 1.89)
        self.assertEqual((t["side"], t["holding_ms"], t["signal"]), ("LONG", 2 * H, "4H BUY · уровень 100.0"))

    def test_the_fixture_answer_is_what_terminan_computes(self):
        # The browser test serves this answer; it must not drift from the Python arithmetic.
        resp = DOC["response"]
        trades = sv.assign_regimes(sorted((sv.journal_trade(r) for r in DOC["raw_journal_trades"]),
                                          key=lambda t: t["entry_ms"], reverse=True))
        approx_equal(self, resp["trades"], trades)
        approx_equal(self, resp["stats"], sv.statistics(trades))
        self.assertIs(resp["test_fixture"], True)
        # Grid's whole-history totals in the fixture agree with the same three trades
        wh, st = resp["whole_history"], resp["stats"]
        self.assertEqual((wh["trades"], wh["wins"]), (st["trades"], 2))
        for a, b in ((wh["net_pnl"], st["total"]), (wh["profit_factor"], st["profit_factor"]), (wh["max_drawdown"], st["max_drawdown"])):
            self.assertAlmostEqual(a, b)
        self.assertIs(resp["honesty"]["trading_authorized"], False)


class StatisticsEdges(unittest.TestCase):
    def trade(self, entry, exit_, pct, pnl=None, **kw):
        return {"id": str(entry), "side": "LONG", "entry_ms": entry, "exit_ms": exit_, "net_pct": pct, "net_pnl": pnl,
                "exit_reason": "TP" if pct and pct > 0 else "SL", "holding_ms": None if exit_ is None else exit_ - entry,
                "fee": None, "tp_net_pct": None, **kw}

    def test_empty_open_only_and_percent_unit(self):
        self.assertEqual(sv.statistics([])["trades"], 0)
        st = sv.statistics([self.trade(0, None, None)])
        self.assertEqual((st["trades"], st["open"], st["profit_factor"]), (0, 1, None))
        st = sv.statistics([self.trade(0, H, 0.5), self.trade(H, 2 * H, 0.25, pnl=1.0)])
        self.assertEqual(st["unit"], "%")  # one trade has no USDT result: everything in %
        self.assertAlmostEqual(st["total"], 0.75)
        self.assertIsNone(st["profit_factor"])  # no losses
        self.assertIsNone(st["sharpe_daily_annualized"])  # one day only

    def test_equity_is_downsampled_but_keeps_the_deepest_point(self):
        trades = [self.trade(i * H, i * H + 1, 1.0 if i != 5000 else -9999.0) for i in range(6000)]
        st = sv.statistics(trades)
        self.assertLessEqual(len(st["equity"]), sv.MAX_EQUITY_POINTS)
        self.assertEqual(max(p["drawdown"] for p in st["equity"]), st["max_drawdown"])
        self.assertEqual(st["equity"][-1]["equity"], st["total"])

    def test_regimes_from_volatility_terciles_and_trend(self):
        trades = [self.trade(i, i + 1, 1.0, vol_24h=v, trend_7d=tr) for i, (v, tr) in
                  enumerate([(1, .1), (2, -.1), (3, .2), (4, .3), (5, -.2), (6, .1)])]
        sv.assign_regimes(trades)
        self.assertEqual([t["regime"] for t in trades], ["vol:low/trend:up", "vol:low/trend:down", "vol:mid/trend:up",
                                                         "vol:mid/trend:up", "vol:high/trend:down", "vol:high/trend:up"])

    def test_simulation_and_paper_trades(self):
        run = {"run_id": "r1", "method": "m", "pattern": "p", "direction": "short",
               "trades": [{"entry_ts_ms": 0, "exit_ts_ms": 60_000, "split": "train", "net_return_bps": -12.5},
                          {"entry_ts_ms": "x", "exit_ts_ms": 1, "net_return_bps": 1}]}
        t, = sv.simulation_trades(run)
        self.assertEqual((t["side"], t["net_pct"], t["exit_reason"], t["entry_price"]), ("SHORT", -0.125, "TIMEOUT", None))
        p = sv.paper_trade({"side": "long", "qty": "2", "entry_ts_ms": 0, "entry_price": "50", "exit_ts_ms": 10,
                            "exit_price": "51", "gross_pnl": "2", "fees": "0.1", "net_pnl": "1.9", "exit_role": "tp"})
        self.assertEqual((p["exit_reason"], p["notional"], p["holding_ms"]), ("TP", 100.0, 10))
        self.assertAlmostEqual(p["net_pct"], 1.9)


class JournalPaging(unittest.TestCase):
    def setUp(self):
        self.calls = []
        p = mock.patch.object(data, "grid_endpoint", return_value=("http", "127.0.0.1", 1, ""))
        p.start(); self.addCleanup(p.stop)
        data.reset_caches(); self.addCleanup(data.reset_caches)

    def page(self, rows, truncated, **over):
        return {"schema": "grid.strategy-journal.v1", "simulation": True, "trading_authorized": False,
                "truncated": truncated, "trades": rows, **over}

    @staticmethod
    def row(ms, price=100.0):
        return {"entry_ts_ms": ms, "timeframe": "1H", "level_type": "BUY", "level_price": price, "direction": "LONG",
                "entry_price": 100.0, "exit_ts_ms": ms + 1, "exit_price": 101.0, "exit_reason": "TP", "net_pnl": 0.89,
                "net_bps": 89.0, "fees": 0.11, "take_profit": 101.0, "stop_loss": 99.0}

    def test_pages_go_back_in_time_and_drop_duplicates_of_the_boundary_millisecond(self):
        pages = [self.page([self.row(30), self.row(20), self.row(10)], True),
                 self.page([self.row(10), self.row(10, 99.0), self.row(5)], False)]

        def journal(symbol, part=None, **k):
            self.calls.append(k)
            return pages[len(self.calls) - 1]
        with mock.patch.object(data, "strategy_journal", side_effect=journal):
            trades, reason = sv._journal_pages("BTCUSDT", "legacy_grid", "V1", 0, 100, 50)
        self.assertIsNone(reason)
        self.assertEqual([t["entry_ms"] for t in trades], [30, 20, 10, 10, 5])
        self.assertEqual([(c["start_ms"], c["end_ms"], c["limit"]) for c in self.calls], [(0, 100, 1000), (0, 11, 1000)])

    def test_a_long_and_a_short_of_one_moment_are_two_trades(self):
        legs = [{**DOC["raw_journal_trades"][0], "level_id": 7 + k, "direction": d} for k, d in enumerate(("LONG", "SHORT"))]
        page = {"simulation": True, "trading_authorized": False, "truncated": False, "trades": legs}
        with mock.patch.object(data, "strategy_journal", return_value=page):
            trades, _ = sv._journal_pages("BTCUSDT", "hedge_pairs", "V1", 0, 2**62, 50)
        self.assertEqual(sorted(t["side"] for t in trades), ["LONG", "SHORT"])

    def test_budget_deadline_and_refused_flags(self):
        with mock.patch.object(data, "strategy_journal", return_value=self.page([self.row(9), self.row(8)], True)):
            trades, reason = sv._journal_pages("BTCUSDT", "legacy_grid", "V1", 0, 100, 1)
        self.assertEqual((len(trades), reason), (1, "MAX_TRADES"))
        calls = iter([self.page([self.row(50), self.row(40)], True)])

        def slow(*a, **k):
            try:
                return next(calls)
            except StopIteration:
                raise data.DeadlineExceeded("overall deadline exceeded") from None
        with mock.patch.object(data, "strategy_journal", side_effect=slow):
            trades, reason = sv._journal_pages("BTCUSDT", "legacy_grid", "V1", 0, 100, 50)
        self.assertEqual((len(trades), reason), (2, "DEADLINE"))
        for bad in ({"simulation": False}, {"trading_authorized": True}):
            with mock.patch.object(data, "strategy_journal", return_value=self.page([self.row(1)], False, **bad)):
                with self.assertRaises(data.GridUnavailable):
                    sv._journal_pages("BTCUSDT", "legacy_grid", "V1", 0, 100, 50)

    def test_refuses_bad_parameters_before_grid(self):
        with mock.patch.object(data, "strategy_journal") as journal:
            for args in (("BTCUSDT", "orders", "V1"), ("BTCUSDT", "journal:legacy_grid", "V1&x=1"),
                         ("btc usdt", "journal:legacy_grid", "V1"), ("BTCUSDT", "journal:legacy_grid", "")):
                with self.assertRaises(ValueError):
                    sv.trades(*args)
            with self.assertRaises(ValueError):
                sv.trades("BTCUSDT", "journal:legacy_grid", "V1", 10, 5)
            with self.assertRaises(ValueError):
                sv.layers("BTCUSDT", 0, 10, "levels,orders")
            journal.assert_not_called()


class WholeHistory(unittest.TestCase):
    def test_grid_failures_and_authority_become_an_error_field(self):
        with mock.patch.object(data, "strategy_journal", side_effect=data.GridUnavailable("x")):
            self.assertEqual(sv.whole_history("BTCUSDT", "legacy_grid", "V1"), {"error": "UNAVAILABLE"})
        with mock.patch.object(data, "strategy_journal", return_value={"trading_authorized": True, "trades": 1}):
            self.assertEqual(sv.whole_history("BTCUSDT", "legacy_grid", "V1"), {"error": "UNAVAILABLE"})


class Routes(unittest.TestCase):
    def setUp(self):
        data.reset_caches(); self.addCleanup(data.reset_caches)

    def test_served_files(self):
        for path in ("/static/strategy_view.js", "/static/strategy_view.css"):
            self.assertIn(path, STATIC_FILES)
        self.assertEqual(STATIC_FILES["/static/strategy_view.css"][1], "text/css; charset=utf-8")
        # the fixture lives outside the package and is never served
        self.assertNotIn("fixtures", json.dumps(STATIC_FILES))
        self.assertFalse((Path(sv.__file__).parent / "fixtures").exists())

    def test_journal_trades_through_grid_with_the_read_token_only(self):
        fake, raw = FakeGrid(), DOC["raw_journal_trades"]
        base = fake.body

        def body(path, query):
            if path == "strategy-journal/trades":
                return {"schema": "grid.strategy-journal.v1", "simulation": True, "trading_authorized": False,
                        "truncated": False, "trades": raw}
            if path == "strategy-journal/stats":
                return {"schema": "grid.strategy-journal.v1", "simulation": True, "trading_authorized": False,
                        "variant": query["variant"][0], "trades": 3, "wins": 2, "net_pnl": 1.17, "fees": 0.33,
                        "profit_factor": 2.054, "max_drawdown": 1.11, "equity": [[1, 1.89], [2, "x"], [3, 1.17]],
                        "exit_reasons": {"TP": 1, "SL": 1, "TIME": 1, "<b>": "1"}}
            if path == "chart-layers":
                return {**DOC["layers"], "start_ms": int(query["start_ms"][0]), "end_ms": int(query["end_ms"][0])}
            return base(path, query)
        fake.body = body
        with fake.serve(token="read-secret"), terminan_server() as get:
            status, _, d = get("/api/strategy-view/trades?symbol=BTCUSDT&source=journal:legacy_grid&run=FIXTURE_V1")
            self.assertEqual(status, 200)
            self.assertEqual(len(d["trades"]), 3)
            self.assertAlmostEqual(d["stats"]["total"], 1.17)
            self.assertIs(d["honesty"]["trading_authorized"], False)
            self.assertIs(d["test_fixture"], False)
            self.assertNotIn("read-secret", json.dumps(d))
            wh = d["whole_history"]
            self.assertEqual((wh["trades"], wh["max_drawdown"], wh["equity"]), (3, 1.11, [[1, 1.89], [3, 1.17]]))
            self.assertEqual(wh["exit_reasons"], {"TP": 1, "SL": 1, "TIME": 1})
            status, _, layers = get("/api/strategy-view/layers?symbol=BTCUSDT&start_ms=0&end_ms=86400000&layers=levels")
            self.assertEqual((status, layers["layers"]["levels"]["rows"][0]["tests"]), (200, 2))
            status, _, src = get("/api/strategy-view/sources")
            self.assertEqual(status, 200)
            ids = [s["id"] for s in src["sources"]]
            for strategy in data.JOURNAL_STRATEGIES:  # every strategy of the journal is a source here
                self.assertIn("journal:" + strategy, ids)
            self.assertTrue({"simulation", "paper"} <= set(ids))
            status, _, err = get("/api/strategy-view/trades?symbol=BTCUSDT&source=orders&run=V1")
            self.assertEqual(status, 400)
        self.assertTrue(fake.requests)
        self.assertTrue(all(token == "read-secret" for _, token in fake.requests))
        query = dict(q for q in fake.queries if q[0] == "strategy-journal/trades")
        self.assertEqual(query["strategy-journal/trades"]["limit"], ["1000"])

    def test_the_rating_of_the_accounts_is_one_record_or_nothing(self):
        fake, asked, now = FakeGrid(), [], {}

        def body(path, query):
            asked.append((path, {k: v[0] for k, v in query.items()}))
            return {"schema": "grid.strategy-journal.v1", "simulation": True, "trading_authorized": False, "record": now["record"], "rows": []}
        fake.body = body
        with fake.serve(token="read-secret"), terminan_server() as get:
            for page, strategy, name in (("rating", "every_trade", "RATING"), ("designed", "designed_strategies", "PORTFOLIO")):
                for record, shown in (({"total": {"settings": 2}}, {"total": {"settings": 2}}), (None, None), ("x", None)):
                    now["record"] = record
                    status, _, d = get(f"/api/{page}?symbol=BTCUSDT")
                    self.assertEqual((status, d["record"], d["trading_authorized"]), (200, shown, False))
                    self.assertEqual(asked[-1], ("strategy-journal/configs", {"symbol": "BTCUSDT", "strategy": strategy, "name": name}))
                self.assertGreaterEqual(get(f"/api/{page}?symbol=bad%20one")[0], 400)

    def test_the_globe_has_one_record_and_its_layers(self):
        fake, asked = FakeGrid(), []

        def body(path, query):
            asked.append(query["name"][0])
            return {"schema": "grid.strategy-journal.v1", "simulation": True, "trading_authorized": False, "record": {"at": "AA=="}, "rows": []}
        fake.body = body
        with fake.serve(token="read-secret"), terminan_server() as get:
            for address, name in (("/api/globe?symbol=BTCUSDT", "GLOBE"), ("/api/globe?symbol=BTCUSDT&layer=QMECH", "LAYER:QMECH")):
                status, _, d = get(address)
                self.assertEqual((status, d["record"], d["trading_authorized"], asked[-1]), (200, {"at": "AA=="}, False, name))
            self.assertEqual(get("/api/globe?symbol=BTCUSDT&layer=a%27b")[0], 400)

    def test_the_maths_page_and_its_records(self):
        fake = FakeGrid()
        base = fake.body
        head = {"schema": "grid.strategy-journal.v1", "simulation": True, "trading_authorized": False}

        def body(path, query):
            if path == "strategy-journal/records":
                return {**head, "journals": [{"strategy": "smart_money", "best": []}], "models": []}
            if path == "strategy-journal/configs":
                name = query["name"][0]
                return {**head, "record": None if name.endswith("MOVING") else {"strategy": name}, "rows": []}
            return base(path, query)
        fake.body = body
        with fake.serve(token="read-secret"), terminan_server() as get:
            status, _, d = get("/api/math-view?symbol=BTCUSDT")
            self.assertEqual((status, d["trading_authorized"], d["engine"]["strategy"]), (200, False, "ENGINE"))
            self.assertEqual(([r["strategy"] for r in d["learning"]], d["journals"][0]["strategy"]), (["PORTFOLIO_ONE"], "smart_money"))
        page = (Path(sv.__file__).parent / "math_view.html").read_text(encoding="utf-8")
        for path in ("/static/math_view.js", "/static/smart_money.js", "/static/smart_reason.js", "/static/known_reason.js"):
            self.assertIn(path, STATIC_FILES)
        self.assertIn("trading_authorized=false", page)

    def test_page_is_served(self):
        import http.client
        from contextlib import closing
        from http.server import ThreadingHTTPServer
        import threading
        from terminan.server import Handler
        with mock.patch.object(Handler, "log_message"), ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            worker = threading.Thread(target=server.serve_forever); worker.start()
            try:
                with closing(http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)) as c:
                    c.request("GET", "/strategies")
                    r = c.getresponse(); body = r.read().decode()
                    self.assertEqual(r.status, 200)
                    self.assertIn("/static/strategy_view.js", body)
                    self.assertIn("trading_authorized=false", body)
            finally:
                server.shutdown(); worker.join()


if __name__ == "__main__":
    unittest.main()
