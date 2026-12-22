"""Ported from donor Strattester tests/marketdata/test_l2_recorder.py plus negative controls."""
import unittest
from market_math_l2_absorption import L2Book, L2AbsorptionDetector


def detector():
    d = L2AbsorptionDetector(tick_size=.01, wall_multiple=3)
    d.on_snapshot(100, [['100.00', '50'], ['99.99', '10'], ['99.98', '10']], [['100.01', '10']])
    return d


class L2AbsorptionTests(unittest.TestCase):
    def test_wall_requires_relative_depth_and_persistence(self):
        book = L2Book(tick_size=.01, wall_multiple=3)
        book.snapshot(100, [['100.00', '50'], ['99.99', '10'], ['99.98', '12']], [['100.01', '8']])
        book.delta(200, bids=[['100.00', '48']], asks=[])
        wall = book.wall_at(100.00, 'bid', now=200, min_persistence_ms=100)
        self.assertIsNotNone(wall)
        self.assertGreaterEqual(wall.multiple, 3)
        self.assertIsNone(book.wall_at(100.00, 'bid', now=150, min_persistence_ms=100))

    def test_removed_wall_is_marked_spoof_candidate(self):
        book = L2Book(tick_size=.01, wall_multiple=3)
        book.snapshot(100, [['100.00', '50'], ['99.99', '10'], ['99.98', '10']], [['100.01', '8']])
        book.delta(150, bids=[['100.00', '0']], asks=[])
        self.assertTrue(book.was_removed(100.00, 'bid', since=100))

    def test_true_l2_absorption_needs_wall_trade_hits_and_replenishment(self):
        d = detector()
        d.on_trade(110, 100.00, 15, 'Sell')
        d.on_delta(120, bids=[['100.00', '45']], asks=[])
        d.on_trade(130, 100.00, 15, 'Sell')
        x = d.signal(level=100.00, side='long', now=140, min_executed=20, min_replenishment=10)
        self.assertIsNotNone(x)
        self.assertGreaterEqual(x.executed_at_level, 30)
        self.assertGreaterEqual(x.replenished, 10)

    def test_no_signal_without_enough_execution(self):
        d = detector()
        d.on_trade(110, 100.00, 5, 'Sell')
        d.on_delta(120, bids=[['100.00', '60']], asks=[])
        self.assertIsNone(d.signal(level=100.00, side='long', now=140, min_executed=20, min_replenishment=10))

    def test_no_signal_when_wall_was_pulled(self):
        d = detector()
        d.on_trade(110, 100.00, 30, 'Sell')
        d.on_delta(120, bids=[['100.00', '0']], asks=[])
        d.on_delta(125, bids=[['100.00', '50']], asks=[])
        self.assertIsNone(d.signal(level=100.00, side='long', now=140, min_executed=20, min_replenishment=0))

    def test_buy_aggression_does_not_count_for_long_absorption(self):
        d = detector()
        d.on_trade(110, 100.00, 40, 'Buy')
        d.on_delta(120, bids=[['100.00', '60']], asks=[])
        self.assertIsNone(d.signal(level=100.00, side='long', now=140, min_executed=20, min_replenishment=0))


if __name__ == '__main__':
    unittest.main()
