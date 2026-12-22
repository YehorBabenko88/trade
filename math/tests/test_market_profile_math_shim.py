"""``market_profile_math`` compatibility shim versus Math main's module.

Math ``origin/main`` (5553d21) ships ``python/market_profile_math.py``; Grid
``grid/market_api.py`` and the Terminan companion import it. On this line the
kernels live in ``market_math`` and ``market_profile_math`` re-exports them.

Expected values below were computed by running main's file
(``git show origin/main:python/market_profile_math.py``, 5553d21) on each input
when this test was written; they are fixed here so the test is self-contained.
An out-of-repo differential run of 45,007 random vectors (seeded) against
main's file found no difference except the one pinned in
``test_price_mode_bucket_keys_are_value_equal_with_tick_exponent``. ``market_math``
also refuses some inputs main silently accepted (pinned in
``test_stricter_domain_than_main``).
"""
import ast
import importlib
import pathlib
import unittest
from decimal import Decimal as D
from decimal import Decimal  # noqa: F401  (eval of expected reprs)

ROOT = pathlib.Path(__file__).resolve().parents[1]

# Public names of origin/main:python/market_profile_math.py (5553d21).
MAIN_PUBLIC_NAMES = ['Context', 'Decimal', 'Inexact', 'MAX_EMAX', 'MAX_ORDERFLOW_BATCH', 'MAX_STREAM_BUCKETS', 'MAX_STREAM_EVENTS', 'MIN_EMIN', 'Mapping', 'ROUND_FLOOR', 'aggregate_orderflow', 'aggregate_orderflow_stream', 'executed_volume_delta', 'flow_window_metrics', 'isfinite', 'large_liquidity_levels', 'orderflow_volume_metrics', 'price_bucket', 'tape_velocity_metrics', 'untouched_decimal_levels', 'untouched_timeframe_levels', 'volume_profile_poc', 'wall_notional', 'wall_turnover_ratios']

# (function, args, kwargs, repr of main's result)
VECTORS = [
    ("price_bucket",(D('100.125'),D('0.25')),{},
     "Decimal('100.25')"),
    ("price_bucket",(D('100.124'),D('0.01')),{},
     "Decimal('100.12')"),
    ("price_bucket",(D('7'),D('5')),{},
     "Decimal('5')"),
    ("volume_profile_poc",({D('100'):D('5'),D('101'):D('7'),D('102'):D('7')},),{},
     "Decimal('101')"),
    ("volume_profile_poc",({D('100'):D('5'),D('101'):D('7'),D('103'):D('7')},),{'close':D('102')},
     "Decimal('101')"),
    ("volume_profile_poc",({},),{},
     'None'),
    ("executed_volume_delta",(D('12.5'),D('3.25')),{},
     "Decimal('9.25')"),
    ("wall_notional",(D('101.5'),D('20')),{},
     "Decimal('2030.0')"),
    ("tape_velocity_metrics",([(1000,D('100.01'),D('2'),'Buy'),(1500,D('100.05'),D('1'),'Sell'),(1900,D('101'),D('9'),'Buy')],D('100'),D('0.01'),1000,D('10'),1900),{'observed_price':D('100.03')},
     "(Decimal('2'), Decimal('300.07'), Decimal('200.02'), Decimal('100.05'), Decimal('3'))"),
    ("flow_window_metrics",([(1000,D('50'),'buy'),(2000,D('20'),'2'),(3000,D('5'),'x'),(5000,D('7'),'buy')],3000,3),{},
     "{'turnover_usd': Decimal('75'), 'trades': 3, 'buy_usd': Decimal('50'), 'sell_usd': Decimal('20'), 'trades_per_second': Decimal('1')}"),
    ("wall_turnover_ratios",(D('100'),D('30'),{'1m':D('1500'),'5m':D('0.5')}),{},
     "{'wall_usd': Decimal('3000'), 'ratios': {'1m': Decimal('2'), '5m': Decimal('3000')}, 'observed_turnover': {'1m': Decimal('1500'), '5m': Decimal('0.5')}}"),
    ("untouched_decimal_levels",([(0,D('105'),D('100')),(60000,D('104'),D('101')),(120000,D('103'),D('99'))],),{},
     "(('high', Decimal('105'), 0), ('high', Decimal('104'), 60000), ('high', Decimal('103'), 120000), ('low', Decimal('99'), 120000))"),
    ("untouched_timeframe_levels",([{'t':0,'h':105.0,'l':100.0},{'t':3600000,'h':104,'l':'101'},{'t':7200000,'h':106.5,'l':102.0,'complete':True},{'t':10800000,'h':110,'l':90,'complete':False}],'1h',4*3600000),{'tick_size':0.5,'max_levels':10},
     "[{'timeframe': '1h', 'side': 'low', 'price': 100.0, 'origin_ms': 0, 'confirmed_ms': 3600000}, {'timeframe': '1h', 'side': 'low', 'price': 101.0, 'origin_ms': 3600000, 'confirmed_ms': 7200000}, {'timeframe': '1h', 'side': 'high', 'price': 106.5, 'origin_ms': 7200000, 'confirmed_ms': 10800000}, {'timeframe': '1h', 'side': 'low', 'price': 102.0, 'origin_ms': 7200000, 'confirmed_ms': 10800000}]"),
    ("orderflow_volume_metrics",([(D('100'),D('2'),'buy'),(D('100.5'),D('1.5'),'sell'),(D('99'),D('0.25'),'unknown')],D('3')),{},
     "{'buy_volume': Decimal('2'), 'sell_volume': Decimal('1.5'), 'unknown_volume': Decimal('0.25'), 'delta': Decimal('0.5'), 'cumulative_delta': Decimal('3.5'), 'imbalance': Decimal('0.1428571428571428571428571429'), 'trade_count': 3}"),
    ("aggregate_orderflow",([(1000,D('100'),D('2'),'buy'),(1999,D('100.5'),D('1.5'),'sell'),(2000,D('99'),D('0.25'),'unknown')],),{'mode':'time','interval_ms':1000},
     "((1000, {'buy_volume': Decimal('2'), 'sell_volume': Decimal('1.5'), 'unknown_volume': Decimal('0'), 'delta': Decimal('0.5'), 'cumulative_delta': Decimal('0.5'), 'imbalance': Decimal('0.1428571428571428571428571429'), 'trade_count': 2}), (2000, {'buy_volume': Decimal('0'), 'sell_volume': Decimal('0'), 'unknown_volume': Decimal('0.25'), 'delta': Decimal('0'), 'cumulative_delta': Decimal('0.5'), 'imbalance': None, 'trade_count': 1}))"),
    ("aggregate_orderflow_stream",([(5,D('100'),D('2'),'buy'),(70000,D('100.5'),D('1'),'sell')],),{'mode':'time','interval_ms':60000,'initial_delta':D('-1')},
     "((0, {'buy_volume': Decimal('2'), 'sell_volume': Decimal('0'), 'unknown_volume': Decimal('0'), 'delta': Decimal('2'), 'cumulative_delta': Decimal('1'), 'imbalance': Decimal('1'), 'trade_count': 1}), (60000, {'buy_volume': Decimal('0'), 'sell_volume': Decimal('1'), 'unknown_volume': Decimal('0'), 'delta': Decimal('-1'), 'cumulative_delta': Decimal('0'), 'imbalance': Decimal('-1'), 'trade_count': 1}))"),
    ("large_liquidity_levels",({D('99.9'):D('2000'),D('99.5'):D('10'),D('98'):D('5000')},{D('100.1'):D('10'),D('100.2'):D('3000')},D('100'),D('0.1')),{'min_notional':D('1000'),'min_relative':D('2')},
     "(('bid', Decimal('98'), Decimal('490000'), Decimal('2E+1'), Decimal('2.452452452452452452452452452')),)"),
]


class MarketProfileMathShimTest(unittest.TestCase):
    def setUp(self):
        self.shim = importlib.import_module('market_profile_math')
        self.market_math = importlib.import_module('market_math')

    def test_every_public_name_of_main_exists(self):
        missing = [n for n in MAIN_PUBLIC_NAMES if not hasattr(self.shim, n)]
        self.assertEqual(missing, [])

    def test_functions_are_the_single_market_math_implementation(self):
        for name in self.shim.__all__:
            self.assertIs(getattr(self.shim, name), getattr(self.market_math, name), name)

    def test_shim_defines_no_code(self):
        tree = ast.parse((ROOT / 'python' / 'market_profile_math.py').read_text(encoding='utf-8'))
        defs = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda))]
        self.assertEqual(defs, [])

    def test_vectors_match_main(self):
        self.assertEqual(len(VECTORS), 17)
        for name, args, kwargs, expected in VECTORS:
            with self.subTest(name=name, args=args):
                self.assertEqual(repr(getattr(self.shim, name)(*args, **kwargs)), expected)

    def test_price_mode_bucket_keys_are_value_equal_with_tick_exponent(self):
        # main: Decimal('84.6') (quotient exponent, context-precision floor);
        # market_math: exact floor, key carries the tick exponent -> Decimal('84.60').
        trades = [(0, D('84.6'), D('1'), 'buy'), (1, D('84.609'), D('2'), 'sell')]
        ((key, metrics),) = self.shim.aggregate_orderflow(trades, mode='price', tick_size=D('0.01'))
        self.assertEqual(key, D('84.6'))
        self.assertEqual(str(key), '84.60')
        self.assertEqual(repr(metrics), "{'buy_volume': Decimal('1'), 'sell_volume': Decimal('2'), "
                         "'unknown_volume': Decimal('0'), 'delta': Decimal('-1'), 'cumulative_delta': Decimal('-1'), "
                         "'imbalance': Decimal('-0.3333333333333333333333333333'), 'trade_count': 2}")

    def test_stricter_domain_than_main(self):
        # main skipped an event with a negative timestamp; market_math refuses it.
        with self.assertRaises(ValueError):
            self.shim.flow_window_metrics([(-9000, D('7'), 'buy')], 3000, 3)

    def test_invalid_inputs_still_refused(self):
        for args in ((D('-1'), D('1')), (D('NaN'), D('1')), (1.5, D('1')), (D('1'), D('0'))):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.shim.price_bucket(*args)
        with self.assertRaises(ValueError):
            self.shim.volume_profile_poc({}, close=D(1))

    def test_pyproject_ships_the_shim(self):
        import tomllib
        project = tomllib.loads((ROOT / 'pyproject.toml').read_text(encoding='utf-8'))
        self.assertIn('market_profile_math', project['tool']['setuptools']['py-modules'])


if __name__ == '__main__':
    unittest.main()
