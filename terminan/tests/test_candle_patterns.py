"""/api/candle-patterns and the reason of an entry: bounds before Grid is asked, contract checked, malformed rows dropped."""
import unittest

from terminan import data
from test_control import GRID_TOKEN, FakeGrid, terminan

PATH = "/market/v1/candle-patterns"
EVENT = {"tf": "15m", "t": 900000, "from_ms": 0, "known_ms": 1800000, "pattern": "engulfing", "direction": 1, "price": 100.5, "strength": 2.0,
         "high": 101.0, "low": 99.0}


def grid_body(**over):
    return {"schema": "grid.candle-patterns.v1", "symbol": "BTCUSDT", "timeframe": "15m", "own": "15m", "longer": ["1h", "4h"],
            "events": [EVENT], "trading_authorized": False, **over}


class CandlePatternTests(unittest.TestCase):
    def setUp(self):
        data.reset_caches()

    def ask(self, body, query="/api/candle-patterns?symbol=BTCUSDT&timeframe=15m&start_ms=0&end_ms=3600000", status=200, path=PATH):
        data.reset_caches()
        grid = FakeGrid()
        grid.overrides[("GET", path)] = (status, body)
        with grid.serve(), terminan() as (client, _):
            code, answer, _ = client.get(query)
        return code, answer, [r for r in grid.requests if r[1] == path]

    def test_rows_pass_and_malformed_ones_are_dropped(self):
        bad = [dict(EVENT, direction=2), dict(EVENT, low=-1), dict(EVENT, known_ms=0), dict(EVENT, pattern="<b>"), dict(EVENT, tf="9m"), "x"]
        code, body, asked = self.ask(grid_body(events=[EVENT, *bad]))
        self.assertEqual((code, body["state"], body["events"], body["dropped"]), (200, "OK", [EVENT], 6))
        self.assertIs(body["trading_authorized"], False)
        self.assertEqual(asked[-1][2], GRID_TOKEN)

    def test_bounds_and_contract(self):
        for bad in ("timeframe=2m&start_ms=0&end_ms=1", "timeframe=5m&start_ms=5&end_ms=5", "timeframe=5m&end_ms=5"):
            code, _, asked = self.ask(grid_body(), "/api/candle-patterns?symbol=BTCUSDT&" + bad)
            self.assertEqual((code, asked), (400, []), bad)
        self.assertEqual(self.ask({"detail": {"error": "WINDOW_TOO_LONG"}}, status=422)[1]["state"], "GRID_REFUSED")
        for broken in (grid_body(trading_authorized=True), grid_body(schema="x"), grid_body(events={})):
            self.assertEqual(self.ask(broken)[0], 503)

    def test_reason_and_entry_statistics(self):
        head = {"schema": "grid.strategy-journal.v1", "symbol": "BTCUSDT", "trading_authorized": False}
        base = "/api/strategy-view/%s?symbol=BTCUSDT&source=journal:untouched_levels&"
        journal = "/market/v1/strategy-journal/"
        code, body, _ = self.ask({**head, "detail": {"target": 1.0}}, base % "detail" + "level_id=7", path=journal + "detail")
        self.assertEqual((code, body["detail"], body["trading_authorized"]), (200, {"target": 1.0}, False))
        for bad in ("", "level_id=-1", "level_id=x"):
            self.assertEqual(self.ask(head, base % "detail" + bad, path=journal + "detail")[0], 400, bad)
        rows = [{"feature": "delta_15m", "net_bps": 1.0}, "x"]
        for run, family in (("UT_POC_1H_DELTA_WITH_BASE", "UT_POC_1H"), ("UR_LVL_1D_BREAK_ALL_WF", "UR_LVL_1D_BREAK")):
            code, body, asked = self.ask({**head, "rows": rows}, base % "entry-stats" + "run=" + run, path=journal + "entry-stats")
            self.assertEqual((code, body["family"], body["rows"], len(asked)), (200, family, rows[:1], 1))
        code, body, asked = self.ask({**head, "rows": rows}, base % "entry-stats" + "run=CL_X", path=journal + "entry-stats")
        self.assertEqual((code, body["rows"], asked), (200, [], []))


if __name__ == "__main__":
    unittest.main()
