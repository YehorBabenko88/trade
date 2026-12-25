"""The strategy journal is served read-only from Grid, with checked parameters."""
import unittest
from unittest import mock

from terminan import data
from terminan.server import STATIC_FILES


class StrategyJournalTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        for p in (mock.patch.object(data, "grid_endpoint", return_value=("http", "127.0.0.1", 1, "")),
                  mock.patch.object(data, "grid_get", side_effect=lambda path, **k: self.calls.append((path, k)) or {})):
            p.start(); self.addCleanup(p.stop)

    def test_paths_and_parameters(self):
        data.strategy_journal("BTCUSDT")
        data.strategy_journal("BTCUSDT", "patterns", strategy="density_bounce")
        data.strategy_journal("BTCUSDT", "trades", variant="LOW_TP20", start_ms=None, limit=5)
        data.strategy_journal("BTCUSDT", "stats", strategy="poc_reversion", variant="ALL")
        data.level_reactions("BTCUSDT", 240)
        self.assertEqual(self.calls, [
            ("strategy-journal", {"symbol": "BTCUSDT", "strategy": "legacy_grid", "wait": 20}),
            ("strategy-journal/patterns", {"symbol": "BTCUSDT", "strategy": "density_bounce", "wait": 5}),
            ("strategy-journal/trades", {"symbol": "BTCUSDT", "strategy": "legacy_grid", "wait": 5,
                                         "variant": "LOW_TP20", "limit": 5}),
            ("strategy-journal/stats", {"symbol": "BTCUSDT", "strategy": "poc_reversion", "wait": 20,
                                        "variant": "ALL"}),
            ("level-reactions", {"symbol": "BTCUSDT", "horizon": 240})])

    def test_refuses_bad_input_and_works_without_grid(self):
        for variant in ("", "low", "A&b=1", None):
            with self.assertRaises(ValueError):
                data.strategy_journal("BTCUSDT", "trades", variant=variant)
        with self.assertRaises(ValueError):
            data.strategy_journal("../x")
        with self.assertRaises(ValueError):
            data.strategy_journal("BTCUSDT", strategy="other")
        self.assertEqual(self.calls, [])
        data.grid_endpoint.return_value = None
        self.assertEqual(data.strategy_journal("BTCUSDT"), {"configured": False, "symbol": "BTCUSDT"})

    def test_grid_documents_are_accepted_by_schema(self):
        # The real client checks the schema of every document: an unregistered one reads as "Grid unavailable".
        for path, schema in (("strategy-journal", "grid.strategy-journal.v1"),
                             ("strategy-journal/trades", "grid.strategy-journal.v1"),
                             ("strategy-journal/patterns", "grid.strategy-journal.v1"),
                             ("strategy-journal/stats", "grid.strategy-journal.v1"),
                             ("level-reactions", "grid.level-reactions.v1")):
            self.assertEqual(data.GRID_DOCUMENT_SCHEMAS[path], schema)

    def test_script_is_served(self):
        self.assertIn("/static/strategy_journal.js", STATIC_FILES)


if __name__ == "__main__":
    unittest.main()
