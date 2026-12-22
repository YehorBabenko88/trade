"""Pure numeric regression; caller availability, lookback, and authority are external."""
import unittest
from decimal import Decimal as D, InvalidOperation, localcontext
from itertools import product
import orderflow_metrics as m


class Aggression(unittest.TestCase):
    def test_strict_decline_and_ties(self):
        for values, expected in (((3, 2, 0), True), ((3, 3, 2), False),
                                 ((0, 1, 2), False), ((3, 2, 3), False)):
            self.assertIs(m._aggression_decay_values(tuple(map(D, values))), expected)

    def test_exact_close_values(self):
        vals = tuple(map(D, ('1.00000000000000000000000000002',
                             '1.00000000000000000000000000001', '1')))
        for prec in (1, 6, 28, 50):
            with localcontext() as ctx:
                ctx.prec = prec
                self.assertTrue(m._aggression_decay_values(vals))
        self.assertEqual(len(set(map(float, vals))), 1)

    def test_all_operands_validated_before_comparison(self):
        for bad in (D('-1'), D('NaN'), D('sNaN'), D('Infinity'), D('-Infinity'),
                    D('1e1001'), D('1e-1001'), D('9'*129), 0, False, '0', 0.0, None):
            for trap in (True, False):
                with self.subTest(bad=str(bad), trap=trap), localcontext() as ctx:
                    ctx.traps[InvalidOperation] = trap
                    with self.assertRaises(ValueError):
                        m._aggression_decay_values((D(1), D(2), bad))

    def test_bounded_inert_window(self):
        class Foreign(list):
            def __len__(self):
                raise AssertionError('foreign hook')
        for values in ((), (D(1),), (D(1),)*(m.MAX_ORDERFLOW_BATCH+1),
                       iter((D(2), D(1))), Foreign([D(2), D(1)])):
            with self.assertRaises(ValueError):
                m._aggression_decay_values(values)
        vals = tuple(map(D, range(m.MAX_ORDERFLOW_BATCH, 0, -1)))
        self.assertTrue(m._aggression_decay_values(vals))

    def test_input_unchanged(self):
        values = [D(2), D(1), D(0)]
        self.assertTrue(m._aggression_decay_values(values))
        self.assertEqual(values, [D(2), D(1), D(0)])


class Divergence(unittest.TestCase):
    def pair(self, p, a, q, b, direction='bullish'):
        return m._cvd_divergence_pair(p, a, q, b, direction=direction)

    def test_oracle_including_signed_cvd(self):
        for p, q, a, b in product(map(D, (1, 2)), map(D, (1, 2)),
                                  map(D, (-1, 0, 1)), map(D, (-1, 0, 1))):
            self.assertIs(self.pair(p, a, q, b), q >= p and b > a)
            self.assertIs(self.pair(p, a, q, b, 'bearish'), q <= p and b < a)

    def test_exact_no_binary64_collapse(self):
        low, high = map(D, ('-1.00000000000000000000000000002',
                            '-1.00000000000000000000000000001'))
        for prec in (1, 6, 28, 50):
            with localcontext() as ctx:
                ctx.prec = prec
                self.assertTrue(self.pair(D(1), low, D(1), high))
                self.assertTrue(self.pair(D(1), high, D(1), low, 'bearish'))
        self.assertEqual(float(low), float(high))

    def test_accumulated_width_not_input_width(self):
        a, b = D('1'+'0'*200), D('1'+'0'*199+'1')
        self.assertTrue(self.pair(D(1), a, D(1), b))
        with self.assertRaises(ValueError):
            self.pair(a, D(0), b, D(1))

    def test_invalid_operands(self):
        invalid = (D('NaN'), D('sNaN'), D('Infinity'), D('-Infinity'), False, 1, 1.0, '1', None)
        for pos, bad, trap in product(range(4), invalid, (True, False)):
            with self.subTest(pos=pos, bad=str(bad), trap=trap), localcontext() as ctx:
                ctx.traps[InvalidOperation] = trap
                args = [D(1), D(0), D(1), D(1)]
                args[pos] = bad
                with self.assertRaises(ValueError):
                    self.pair(*args)

    def test_price_sign_and_cvd_width(self):
        for bad in (D(0), D(-1), D('1e1001'), D('9'*129)):
            with self.assertRaises(ValueError):
                self.pair(bad, D(0), D(1), D(1))
        for bad in (D('1e2001'), D('9'*4271)):
            with self.assertRaises(ValueError):
                self.pair(D(1), bad, D(1), D(1))

    def test_direction_exact_enum(self):
        class Foreign(str):
            def __eq__(self, other):
                raise AssertionError('foreign hook')
        for bad in ('', 'buy', 'BULLISH', True, None, Foreign('bullish')):
            with self.assertRaises(ValueError):
                self.pair(D(1), D(0), D(1), D(1), bad)


if __name__ == '__main__':
    unittest.main()
