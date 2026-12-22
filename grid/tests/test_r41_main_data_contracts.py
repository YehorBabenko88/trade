"""Historical Grid DTO/declared dataset contract; not provider coverage or admission."""
from dataclasses import FrozenInstanceError, asdict
import unittest


class MainDataContracts(unittest.TestCase):
    def test_empty_coverage_and_original_field_shape(self):
        from market_data.coverage import Coverage
        self.assertEqual(asdict(Coverage(None, None, 0)), {
            'earliest': None, 'latest': None, 'count': 0, 'gaps': ()})

    def test_gap_bounds_preserved_and_immutable(self):
        from market_data.coverage import Coverage, TimeRange
        gap = TimeRange(120_000, 180_000)
        coverage = Coverage(60_000, 240_000, 2, (gap,))
        self.assertEqual(asdict(coverage), {
            'earliest': 60_000, 'latest': 240_000, 'count': 2,
            'gaps': ({'start': 120_000, 'end': 180_000},)})
        with self.assertRaises(FrozenInstanceError):
            gap.start = 0
        with self.assertRaises(FrozenInstanceError):
            coverage.count = 4

    def test_all_legacy_dataset_names_and_static_historical_support(self):
        from market_data.datasets import DatasetKind, supports_historical
        expected = (
            'candles', 'mark_price', 'index_price', 'premium_index',
            'open_interest', 'funding', 'long_short_ratio', 'public_trades',
            'public_trade_aggregates', 'orderbook_l2', 'liquidations')
        self.assertEqual(tuple(item.value for item in DatasetKind), expected)
        for value in expected:
            with self.subTest(dataset=value):
                self.assertEqual(supports_historical(DatasetKind(value)),
                                 value not in ('orderbook_l2', 'liquidations'))
        with self.assertRaises(ValueError):
            DatasetKind('not-a-declared-dataset')

if __name__ == '__main__':
    unittest.main(verbosity=2)
