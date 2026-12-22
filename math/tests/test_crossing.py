import unittest
from decimal import Decimal as D
from dataclasses import FrozenInstanceError
from market_math_crossing import CrossingObservation, crossed_prices

class CrossingTests(unittest.TestCase):
    def crossing(self, previous, current, level, contiguous=True, source='exchange_execution'):
        return crossed_prices(CrossingObservation(D(previous), D(current), contiguous, source), D(level))
    def test_up(self): self.assertTrue(self.crossing('99','101','100'))
    def test_down(self): self.assertTrue(self.crossing('101','99','100'))
    def test_lower_endpoint(self): self.assertTrue(self.crossing('99','101','99'))
    def test_upper_endpoint(self): self.assertTrue(self.crossing('99','101','101'))
    def test_stationary(self): self.assertTrue(self.crossing('100','100','100'))
    def test_outside(self): self.assertFalse(self.crossing('99','101','102'))
    def test_gap(self): self.assertFalse(self.crossing('99','101','100',False))
    def test_wrong_source(self): self.assertFalse(self.crossing('99','101','100',source='orderbook'))
    def test_nonpositive(self):
        for a,b,c in [('0','101','100'),('99','0','100'),('99','101','0'),('-1','101','100')]:
            with self.subTest(a=a,b=b,c=c): self.assertFalse(self.crossing(a,b,c))
    def test_exact_decimal(self):
        self.assertFalse(self.crossing('1.00000000000000000000000000001','1.00000000000000000000000000002','1'))
    def test_frozen(self):
        item=CrossingObservation(D(1),D(2),True,'exchange_execution')
        with self.assertRaises(FrozenInstanceError): item.current=D(3)


class NonfinitePolicyTests(unittest.TestCase):
    def test_nonfinite_each_operand(self):
        from decimal import InvalidOperation, localcontext
        for trap in (True, False):
            with localcontext() as ctx:
                ctx.traps[InvalidOperation] = trap
                for value in ('NaN','sNaN','Infinity','-Infinity'):
                    for pos in ('previous','current','level'):
                        with self.subTest(trap=trap,value=value,pos=pos):
                            # A positive infinity at either endpoint used to
                            # falsely count as a crossing of the finite level.
                            data={'previous':D(99),'current':D(99),'level':D(100)}
                            data[pos]=D(value)
                            obs=CrossingObservation(data['previous'],data['current'],True,'exchange_execution')
                            self.assertIs(crossed_prices(obs,data['level']),False)

    def test_infinite_matching_level(self):
        self.assertIs(crossed_prices(CrossingObservation(D(99),D('Infinity'),True,'exchange_execution'),D('Infinity')),False)

    def test_inert_decimal_domain(self):
        for value in (100,100.0,'100',None,True):
            with self.subTest(value=value):
                self.assertIs(crossed_prices(CrossingObservation(D(99),D(101),True,'exchange_execution'),value),False)

    def test_finite_exact_domain_oracle(self):
        from itertools import product
        values=tuple(map(D,('-1','0','1','1.00000000000000000000000000001','2')))
        for a,b,level in product(values,repeat=3):
            with self.subTest(a=a,b=b,level=level):
                expected=(a>0 and b>0 and level>0 and min(a,b)<=level<=max(a,b))
                self.assertIs(crossed_prices(CrossingObservation(a,b,True,'exchange_execution'),level),expected)

    def test_gate_before_numeric_domain(self):
        for contiguous,source in ((False,'exchange_execution'),(True,'orderbook')):
            with self.subTest(contiguous=contiguous,source=source):
                self.assertIs(crossed_prices(CrossingObservation(D('sNaN'),D('Infinity'),contiguous,source),D('NaN')),False)

    def test_existing_math_validator(self):
        import market_math
        import market_math_crossing
        self.assertIs(market_math_crossing._positive_finite_decimal,market_math._positive_finite_decimal)
