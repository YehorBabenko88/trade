from decimal import Decimal
from types import SimpleNamespace
import unittest
from terminan.companion.orderflow_view import make_rows

class OrderFlowViewTests(unittest.TestCase):
    def test_exact_display_and_quality(self):
        m = SimpleNamespace(buy_volume=Decimal("9007199254740993.000000000000000001"),
            sell_volume=Decimal("0.000000000000000001"), delta=Decimal("9007199254740993"),
            cumulative_delta=Decimal("9007199254740993"), imbalance=None)
        row, = make_rows([("bucket", m)], quality="SOURCE_TEST")
        self.assertEqual(row.buy, "9007199254740993.000000000000000001")
        self.assertEqual(row.sell, "1E-18")
        self.assertEqual(row.delta, "9007199254740993")
        self.assertEqual(row.imbalance, "—")
        self.assertEqual(row.quality, "SOURCE_TEST")
    def test_default_quality_and_empty(self):
        self.assertEqual(make_rows([]), ())
        m = SimpleNamespace(buy_volume=1, sell_volume=2, delta=-1, cumulative_delta=-1, imbalance=2)
        self.assertEqual(make_rows([(1,m)])[0].quality, "UNVERIFIED")
        self.assertEqual(make_rows([(1,m)])[0].imbalance, "2")
