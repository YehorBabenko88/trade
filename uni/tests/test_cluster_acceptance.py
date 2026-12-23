import importlib.util
import pathlib
import tempfile
import time
import unittest


path = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "cluster_acceptance.py"
spec = importlib.util.spec_from_file_location("cluster_acceptance", path)
acceptance = importlib.util.module_from_spec(spec)
spec.loader.exec_module(acceptance)


class AcceptanceTests(unittest.TestCase):
    def test_reads_all_fifty_and_identifies_one_stale_book(self):
        symbols = [f"MARKET{i}USDT" for i in range(50)]
        now = int(time.time() * 1000)

        def request(host, port, path, headers=None):
            route, _, query = path.partition("?")
            symbol = query.rsplit("=", 1)[-1]
            if port == 18000:
                self.assertEqual(headers, {"X-Grid-Token": "fixture"})
            if route == "/api/status":
                return {"grid_source": {"connection": "CONNECTED"}}
            if route == "/fleet/state":
                return {"state": "ACTIVE"}
            if route == "/cluster/summary":
                return {"nodes": [{"node_id": "worker", "online": True, "math_ready": True}]}
            if route == "/market/v1/instruments":
                return {"api": "grid.market.v1", "instruments": [
                    {"symbol": item, "status": "Trading"} for item in symbols
                ]}
            if route == "/api/instruments":
                return symbols
            if route == "/market/v1/history":
                return {"schema": "math.backtest.market-history.v1", "symbol": symbol, "candles_1m": [{}]}
            if route == "/api/candles":
                return [{}]
            if route == "/api/observations":
                return {"symbol": symbol, "book": {
                    "t": now - (20000 if symbol == symbols[-1] else 0), "bids": [[1, 1]], "asks": [[2, 1]],
                }}
            if route == "/api/strategy-readiness":
                return {"schema": "math.data.readiness.result.v1", "symbol": symbol,
                        "execution_authority": False, "strategies": [{"ready": True}]}
            self.fail(f"unexpected route {path}")

        with tempfile.TemporaryDirectory() as temp:
            folder = pathlib.Path(temp) / "terminan"
            folder.mkdir()
            (folder / ".env").write_text("TERMINAN_GRID_TOKEN=fixture\n")
            result = acceptance.check({
                "repo": temp, "grid_host": "grid-host", "grid_port": 18000, "terminan_port": 18770,
                "workers": ["worker"], "symbols": symbols,
            }, request)
        self.assertFalse(result["ok"])
        self.assertEqual(sum(row["ok"] for row in result["instruments"]), 49)
        self.assertEqual(set(result["instruments"][-1]["errors"]), {"book"})
