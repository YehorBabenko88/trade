"""Independent numerical and refusal checks; authored for the Math port."""
import unittest
from dataclasses import replace

from math_research.alphafold_training.baselines import MeanReturnBaseline, RidgeBaseline
from math_research.alphafold_training.evaluation import Sample, validate, purged_split, net_returns
from math_research.alphafold_training.runner import ResearchConfig, evaluate_offline
from math_research.alphafold_training.system_audit_calibration import calibration_diagnostics
from math_research.alphafold_training.temporal_provenance_audit import (
    TemporalObservation, audit_temporal_observations,
)


class IndependentNegativeContracts(unittest.TestCase):
    def test_ridge_refuses_overflow_and_bool_configuration(self):
        for cfg in ({'steps': True}, {'penalty': True}, {'learning_rate': True}):
            with self.assertRaises(ValueError):
                RidgeBaseline(**cfg)
        with self.assertRaises(ValueError):
            RidgeBaseline().fit([[1e308], [1e308]], [0., 1.])
        model = RidgeBaseline(penalty=0).fit([[0.], [1.]], [0., 10.])
        with self.assertRaises(ValueError):
            model.predict([[1e308]])
        model.scale = [float('inf')]
        with self.assertRaises(ValueError):
            model.predict([[1.]])

    def test_strict_temporal_types_and_bounds(self):
        row = Sample('X', 1, 2, 1, (1.,), .1)
        for field in ('decision_time', 'label_end_time', 'available_at'):
            for value in (-1, True, 1.):
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    validate([replace(row, **{field: value})])
        for args in [(True, 3, 4, 0), (1., 3, 4, 0), (1, 3, 4, True), (1, 3, 4, .5)]:
            with self.assertRaises(ValueError):
                purged_split([row], *args)

    def test_bool_targets_and_overflow_costs_refused(self):
        for factory in (MeanReturnBaseline, RidgeBaseline):
            with self.assertRaises(ValueError):
                factory().fit([[1]], [True])
        model = MeanReturnBaseline().fit([[1], [2]], [1e308, 1e308])
        self.assertEqual(model.predict([[1]]), [1e308])
        row = Sample('X', 1, 2, 1, (1.,), .1)
        with self.assertRaises(ValueError):
            net_returns([row], [1], 1e308, 1e308)

    def test_gaussian_coverage_known_values(self):
        result = calibration_diagnostics([0.] * 4, [1.] * 4, [0., .5, 2., -3.])
        self.assertEqual(result['coverage_95'], .5)
        self.assertEqual(result['mean_squared_standardized_residual'], 13.25 / 4)

    def test_invalid_calibration_refused(self):
        for mu, scale, targets in [([], [], []), ([0], [0], [0]),
                                   ([0], [1], [float('nan')]),
                                   ([0], [1e-308], [1e308])]:
            with self.subTest(scale=scale), self.assertRaises(ValueError):
                calibration_diagnostics(mu, scale, targets)

    def test_future_revision_and_holdout_refused(self):
        row = TemporalObservation('X', 1, 10, 11, 9, 9, 'declared')
        for invalid in [replace(row, revision_available_ns=11),
                        replace(row, feature_available_ns=11),
                        replace(row, timeframe_ns=0)]:
            with self.assertRaises(ValueError):
                audit_temporal_observations([invalid])
        with self.assertRaises(ValueError):
            audit_temporal_observations([row], held_out_instruments={'X'})

    def test_models_refuse_unfitted_and_schema_drift(self):
        for model in [MeanReturnBaseline(), RidgeBaseline()]:
            with self.assertRaises(ValueError):
                model.predict([[1]])
            model.fit([[1], [2]], [.1, .2])
            with self.assertRaises(ValueError):
                model.predict([[1, 2]])

    def test_prediction_refusal_and_train_only_fit(self):
        rows = [Sample('X', t, t + 1, t, (float(t),), .01) for t in range(1, 10)]
        seen = []
        class BadModel:
            def fit(self, x, y):
                seen.extend(x)
            def predict(self, x):
                return [float('inf')] * len(x)
        with self.assertRaises(ValueError):
            evaluate_offline(rows, BadModel, ResearchConfig(4, 7, 10))
        self.assertEqual(seen, [(1.,), (2.,), (3.,)])


if __name__ == '__main__':
    unittest.main()
