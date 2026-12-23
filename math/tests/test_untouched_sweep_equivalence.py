"""_untouched_price_sweep: the heap sweep must equal the legacy O(n*active) scan byte for byte."""
import random
import time
import unittest
from decimal import Decimal as D

import market_math


def legacy_sweep(candles, tick_size=None):
    """The pre-heap implementation, kept verbatim as the reference."""
    active = {}
    for start, high, low in candles:
        for key, level in list(active.items()):
            side, price, _ = level
            observed = high if side == "high" else low
            boundary = price
            if tick_size is not None:
                boundary = price - tick_size if side == "high" else price + tick_size
            touched = observed >= boundary if side == "high" else observed <= boundary
            if touched:
                del active[key]
        active[("high", high)] = ("high", high, start)
        active[("low", low)] = ("low", low, start)
    return tuple(active.values())


def _same(a, b):
    # repr comparison also catches Decimal('1.0') vs Decimal('1.00') and 1 vs 1.0.
    return [tuple(map(repr, row)) for row in a] == [tuple(map(repr, row)) for row in b]


class UntouchedSweepEquivalence(unittest.TestCase):
    def _candles(self, rng, n, make):
        rows = []
        for i in range(n):
            a, b = make(rng), make(rng)
            rows.append((i * 60000, max(a, b), min(a, b)))
        return rows

    def test_random_float_inputs_match_legacy(self):
        rng = random.Random(20261223)
        makers = (lambda r: float(r.randint(90, 110)),              # many exact ties
                  lambda r: round(r.uniform(90, 110), 1),
                  lambda r: r.uniform(1e-3, 1e3),
                  lambda r: float(r.choice((1, 2, 3))) + r.choice((0.0, 5e-324, 1e-16)))
        for trial in range(400):
            make = makers[trial % len(makers)]
            candles = self._candles(rng, rng.randint(0, 120), make)
            for tick in (None, 0.0, 0.1, 0.5, 1.0, -0.5, rng.uniform(0, 2)):
                self.assertTrue(_same(market_math._untouched_price_sweep(candles, tick),
                                      legacy_sweep(candles, tick)), (trial, tick))

    def test_random_decimal_inputs_match_legacy(self):
        rng = random.Random(7)
        reprs = ("100", "100.0", "100.00", "101", "101.5", "99", "99.50", "98.999999999999999999999999999999",
                 "98.9999999999999999999999999999991", "1E+2", "102")
        for trial in range(400):
            candles = []
            for i in range(rng.randint(0, 80)):
                a, b = D(rng.choice(reprs)), D(rng.choice(reprs))
                candles.append((i, a if a >= b else b, b if a >= b else a))
            for tick in (None, D(0), D("0.5"), D("-0.5"), D("1E-30")):
                self.assertTrue(_same(market_math._untouched_price_sweep(candles, tick),
                                      legacy_sweep(candles, tick)), (trial, tick))

    def test_public_kernels_match_legacy_and_stay_fast_at_cap(self):
        rng = random.Random(3)
        candles = [(i * 60000, D(rng.randint(100, 140)), D(rng.randint(60, 100))) for i in range(300)]
        self.assertTrue(_same(market_math.untouched_decimal_levels(candles), legacy_sweep(candles)))
        # Strictly falling highs and rising lows never touch: every level stays
        # active, the legacy worst case (~110 s at the 20,000 cap).
        worst = [(i * 60000, D(100000 - i), D(1 + i) / D(1000)) for i in range(20000)]
        started = time.monotonic()
        result = market_math.untouched_decimal_levels(worst)
        elapsed = time.monotonic() - started
        self.assertEqual(len(result), 40000)
        self.assertTrue(_same(market_math._untouched_price_sweep(worst[:1500]), legacy_sweep(worst[:1500])))
        self.assertLess(elapsed, 10.0)


if __name__ == "__main__":
    unittest.main()
