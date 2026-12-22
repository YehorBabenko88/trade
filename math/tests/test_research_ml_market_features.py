"""Ported from donor Strattester feat/research-e2e-cli tests/ml/test_market_meta_features.py
(blob bff10c31): external-series and live-microstructure cases, plus negative controls.
Donor rows from build_feature_rows had known_at == bar end; Math rows carry decision_ms.
"""
import unittest
from types import MappingProxyType

from research_ml import FeatureRow
from research_ml_market_features import attach_external_series, attach_live_microstructure


def rows(n):
    # Strict Math clock: features available and mature before decision.
    return tuple(FeatureRow(i * 60000 + 60000, i * 60000 + 59999, i * 60000 + 59999,
                            MappingProxyType({'return_1': 0.0}), 'UNKNOWN') for i in range(n))


SNAP = {
    'bid': 100.0, 'ask': 100.1, 'bid_depth_1': 10, 'ask_depth_1': 5,
    'bid_depth_5': 30, 'ask_depth_5': 20, 'bid_depth_25': 100, 'ask_depth_25': 80,
    'buy_volume': 12, 'sell_volume': 4, 'trade_count': 8,
    'large_buy_volume': 5, 'large_sell_volume': 1,
    'added_bid': 7, 'added_ask': 2, 'removed_bid': 1, 'removed_ask': 6,
}


class MarketFeatureTests(unittest.TestCase):
    def test_external_series_never_reads_after_feature_known_at(self):
        enriched = attach_external_series(rows(3), open_interest=[
            {'open_time': 0, 'known_at': 59999, 'maturity_ms': 59999, 'value': 100},
            {'open_time': 999999, 'known_at': 999999, 'maturity_ms': 999999, 'value': 999},
        ])
        self.assertEqual(enriched[0].values['open_interest'], 100)
        self.assertEqual(enriched[-1].values['open_interest'], 100)
        self.assertEqual(enriched[-1].values['open_interest_change'], 0.0)

    def test_live_microstructure_is_causal_and_marks_missing_and_stale(self):
        r = rows(4)
        snaps = [dict(SNAP, t=r[1].decision_ms - 60000, known_at=r[1].decision_ms - 1, maturity_ms=r[1].decision_ms - 1)]
        out = attach_live_microstructure(r, snaps, max_age_ms=60000)
        self.assertEqual(out[0].values['micro_available'], 0.0)
        self.assertEqual(out[1].values['micro_available'], 1.0)
        self.assertGreater(out[1].values['micro_trade_imbalance'], 0)
        self.assertGreater(out[1].values['micro_depth_imbalance_1'], 0)
        self.assertEqual(out[3].values['micro_available'], 0.0)
        self.assertEqual(out[3].values['micro_stale'], 1.0)

    def test_future_microstructure_snapshot_is_never_read(self):
        r = rows(2)
        out = attach_live_microstructure(r, [{'t': 0, 'known_at': r[0].decision_ms + 1, 'maturity_ms': r[0].decision_ms + 1, 'bid': 100, 'ask': 101}])
        self.assertEqual(out[0].values['micro_available'], 0.0)

    # negative controls
    def test_future_funding_and_declared_bar_maturity_are_not_visible(self):
        r = rows(1)  # decision at 60000
        out = attach_external_series(r, funding=[{'funding_time': 60001, 'known_at': 60001, 'maturity_ms': 60001, 'rate': .01}],
                                     long_short_ratio=[{'open_time': 0, 'known_at': 300000, 'maturity_ms': 300000, 'long_short_ratio': 2.0}])
        self.assertNotIn('funding_rate', out[0].values)
        # Explicit adapter-declared maturity at 300000 is not yet known at 60000
        self.assertNotIn('long_short_ratio', out[0].values)

    def test_values_stay_read_only_and_inputs_are_not_mutated(self):
        r = rows(2)
        out = attach_external_series(r, funding=[{'funding_time': 0, 'known_at': 0, 'maturity_ms': 0, 'rate': .01}])
        self.assertNotIn('funding_rate', r[0].values)
        with self.assertRaises(TypeError):
            out[0].values['funding_rate'] = 1.0

    def test_non_feature_rows_are_refused(self):
        with self.assertRaises(ValueError):
            attach_live_microstructure(({'decision_ms': 0, 'values': {}},))


if __name__ == '__main__':
    unittest.main()
