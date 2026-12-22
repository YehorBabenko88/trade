import math
import unittest
from history_nonlinear import delay_vectors, local_analog_forecast, walk_forward_analog
from history_stochastic import spectral_band_power
from math_research.volatility_regime import VolatilityRegimeDetector


class InstalledResearchWitness(unittest.TestCase):
    def test_spectral_nyquist(self):
        out = spectral_band_power([(-1.)**i for i in range(32)])
        self.assertAlmostEqual(out[-1]['power_share'], 1.0, places=14)
        self.assertAlmostEqual(sum(x['power_share'] for x in out), 1.0, places=14)

    def test_spectral_low_frequency(self):
        out = spectral_band_power([math.sin(2*math.pi*i/32) for i in range(32)])
        self.assertAlmostEqual(out[0]['power_share'], 1.0, places=14)

    def test_spectral_constant_and_short_legacy(self):
        self.assertEqual(spectral_band_power([1.]*7), [])
        self.assertEqual([x['power_share'] for x in spectral_band_power([5.]*32)], [0., 0., 0.])

    def test_spectral_large_scale(self):
        out = spectral_band_power([1e200*(-1.)**i for i in range(32)])
        self.assertTrue(all(math.isfinite(x['power_share']) for x in out))
        self.assertAlmostEqual(out[-1]['power_share'], 1.0, places=14)

    def test_spectral_small_scale(self):
        out = spectral_band_power([1e-200*(-1.)**i for i in range(32)])
        self.assertAlmostEqual(out[-1]['power_share'], 1.0, places=14)

    def test_spectral_nonfinite_refused(self):
        for value in (float('nan'), float('inf'), -float('inf')):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, 'SPECTRAL_FINITE_BINARY64_REQUIRED'):
                    spectral_band_power([1.]*31+[value])

    def test_delay_vectors(self):
        self.assertEqual(delay_vectors([0,1,2,3,4,5], 2, 2, 1), [([2.,0.],3.,2),([3.,1.],4.,3),([4.,2.],5.,4)])

    def test_walk_forward_prefix_invariance(self):
        data = [float(i%4) for i in range(60)]
        alt = data[:40]+[1000.]*20
        a = walk_forward_analog(data, p=2, k=1, theiler=2, min_train=12)
        b = walk_forward_analog(alt, p=2, k=1, theiler=2, min_train=12)
        self.assertTrue(a)
        self.assertEqual([x for x in a if x['origin_index']<39], [x for x in b if x['origin_index']<39])
        self.assertEqual(local_analog_forecast(data[:40], p=2, k=1, theiler=2)['forecast'], 0.)

    def test_regime_hysteresis_and_ineligible(self):
        d = VolatilityRegimeDetector(lookback=20, min_history=3, confirm=1, min_dwell=0)
        def f(rv=.01, vol=1.): return {'realized_volatility':rv,'range_pct':rv,'volume_ratio':vol}
        for _ in range(3): self.assertFalse(d.update('BTC', f())['regime_ready'])
        self.assertEqual(d.update('BTC', f())['regime'], 'QUIET')
        self.assertEqual(d.update('BTC', f(.018,1.5))['regime'], 'EXPANDING')
        self.assertEqual(d.update('BTC', f(.03,2.2))['regime'], 'VOLATILE')
        self.assertEqual(d.update('BTC', f(.006,.7))['regime'], 'EXHAUSTION')
        self.assertEqual(d.update('BTC', f(.004,.5))['regime'], 'QUIET')
        count = len(d.hist['BTC'])
        self.assertEqual(d.update('BTC', f(1.,4.), eligible=False)['regime'], 'QUIET')
        self.assertEqual(len(d.hist['BTC']), count)
        self.assertFalse(d.update('ETH', f())['regime_ready'])


if __name__ == '__main__':
    unittest.main()
