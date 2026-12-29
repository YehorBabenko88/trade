"""/api/cluster-patterns: bounds before Grid is asked, contract checked, malformed rows dropped."""
import unittest

from terminan import data
from test_control import GRID_TOKEN, FakeGrid, terminan

PATH = "/market/v1/cluster-patterns"
EVENT = {"tf": "15m", "t": 0, "known_ms": 900000, "pattern": "absorption", "direction": 1, "price": 100.5, "strength": 2.0, "features": {}}


def grid_body(**over):
    return {"schema": "grid.cluster-patterns.v1", "symbol": "BTCUSDT", "timeframe": "15m", "own": "15m", "longer": ["1h", "4h"],
            "zone_bars": 12, "events": [EVENT], "stats": [], "truncated": False, "trading_authorized": False, **over}


class ClusterPatternTests(unittest.TestCase):
    def setUp(self):
        data.reset_caches()

    def ask(self, body, query="symbol=BTCUSDT&timeframe=15m&start_ms=0&end_ms=3600000", status=200):
        data.reset_caches()
        grid = FakeGrid()
        grid.overrides[("GET", PATH)] = (status, body)
        with grid.serve(), terminan() as (client, _):
            code, answer, _ = client.get("/api/cluster-patterns?" + query)
        return code, answer, [r for r in grid.requests if r[1] == PATH]

    def test_rows_pass_with_the_read_token_and_malformed_ones_are_dropped(self):
        bad = [dict(EVENT, direction=0), dict(EVENT, price=-1), dict(EVENT, known_ms=0), dict(EVENT, pattern="<b>"), "x"]
        code, body, asked = self.ask(grid_body(events=[EVENT, *bad]))
        self.assertEqual((code, body["state"], body["events"], body["dropped"]), (200, "OK", [EVENT], 5))
        self.assertIs(body["trading_authorized"], False)
        self.assertEqual(asked[-1][2], GRID_TOKEN)

    def test_bounds_and_contract(self):
        for bad in ("timeframe=2m&start_ms=0&end_ms=1", "timeframe=5m&start_ms=5&end_ms=5", "timeframe=5m&end_ms=5", "timeframe=5m&start_ms=-1&end_ms=5"):
            code, _, asked = self.ask(grid_body(), "symbol=BTCUSDT&" + bad)
            self.assertEqual((code, asked), (400, []), bad)
        self.assertEqual(self.ask({"detail": {"error": "WINDOW_TOO_LONG"}}, status=422)[1]["state"], "GRID_REFUSED")
        for broken in (grid_body(trading_authorized=True), grid_body(schema="x"), grid_body(events={})):
            self.assertEqual(self.ask(broken)[0], 503)


if __name__ == "__main__":
    unittest.main()
