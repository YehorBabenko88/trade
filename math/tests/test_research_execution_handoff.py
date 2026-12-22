"""Ported from donor Strattester (agent7/gateway-canonical-owned-copy-20261111):
tests/engine/test_data_first_admission.py (blob 9e7703c0) and
tests/research/test_owned_receipt_compatibility.py (blob 6658ba54), adapted
from Strattester's SQLite market store to Math's adapter-supplied frozen rows,
plus negative controls. Producer is 'math'; legacy 'strattester' still validates.
"""
import copy
import unittest
import uuid

from math_backtest.market_store import Candle, MemoryMarketStore
from math_paper.contracts import DataRequirement, StrategyDefinition
from math_paper.research_execution import (
    ResearchExecutionPermit, execute_frozen_strategy, require_execution_permission,
    requirement_window, step_ms)
from math_paper.research_handoff import (
    FrozenDatasets, digest, execute_owned, freeze_inputs, validate)


class SumStrategy:
    def run(self, candles, checkpoint=None):
        return {'sum': sum(c.close for c in candles)}


class Count:
    calls = 0

    def run(self, candles, checkpoint=None):
        type(self).calls += 1
        return sum(1 for _ in candles)


REQ = (DataRequirement('candles', ('1m',)),)
DEFINITION = StrategyDefinition('receipt-sum', '1', REQ, SumStrategy)
META = dict(source_identity='synthetic:fixture', market_type='linear', producer_identity='synthetic:owner',
            source_revision='a' * 40, model={'kind': 'synthetic', 'version': '1'},
            execution_assumptions={'fees': 0, 'slippage': 0, 'execution': 'none'})


def candle(t, close=2, **kw):
    row = dict(symbol='BTCUSDT', timeframe='1m', open_time=t, open=1, high=2, low=1, close=close,
               volume=1, turnover=None, complete=1)
    row.update(kw)
    return row


class History:
    """Stand-in for the versioned Grid history adapter (no store, no network)."""

    def __init__(self, rows):
        self.rows = rows
        self.calls = 0

    def frozen_rows(self, symbol, dataset, timeframe, start_ms, end_ms):
        self.calls += 1
        return [r for r in self.rows if start_ms <= r['open_time'] <= end_ms]


class Results:
    def __init__(self):
        self.producer_epoch = str(uuid.uuid4())
        self.begun, self.complete, self.aborted = [], {}, []

    def begin_owned(self, run_id):
        self.begun.append(run_id)

    def complete_owned(self, run_id, record, lease_validator):
        self.complete[run_id] = copy.deepcopy(record)

    def abort_owned(self, run_id):
        self.aborted.append(run_id)


def produce(definition=DEFINITION, rows=None, **kwargs):
    results = Results()
    history = History(rows if rows is not None else [candle(0), candle(60000)])
    execute_owned(definition, history, 'BTCUSDT', 0, 60000, results, closed_before_ms=999999,
                  clock_ms=lambda: 999999, **META, **kwargs)
    return results


def only_record(results):
    (record,) = results.complete.values()
    return record


def rehash(record):
    record['dataset']['fingerprint'] = digest(dict(
        dataset={k: v for k, v in record['dataset'].items() if k != 'fingerprint'},
        rows=record['input_snapshot']))
    record['completion_receipt'] = digest({k: v for k, v in record.items() if k != 'completion_receipt'})
    return record


class ExecutionPermitTests(unittest.TestCase):
    def frozen(self, rows):
        frozen, _ = freeze_inputs(StrategyDefinition('count', '1', REQ, Count), History(rows), 'BTCUSDT',
                                  0, rows[-1]['open_time'] if rows else 0)
        return frozen

    def test_disabled_executor_requires_explicit_bound_research_permission(self):
        d = StrategyDefinition('count', '1', REQ, Count, enabled=False)
        before = Count.calls
        with self.assertRaisesRegex(ValueError, 'disabled'):
            execute_frozen_strategy(d, self.frozen([candle(0)]), 'BTCUSDT', start_ms=0, end_ms=0, closed_before_ms=10**9)
        self.assertEqual(Count.calls, before)

    def test_bound_research_permission_never_skips_data_requirements(self):
        d = StrategyDefinition('count', '1', REQ, Count, enabled=False)
        permit = ResearchExecutionPermit.for_strategy(d, reason='synthetic regression')
        frozen = self.frozen([candle(0)])
        with self.assertRaises(RuntimeError):  # bar 0 not closed yet
            execute_frozen_strategy(d, frozen, 'BTCUSDT', start_ms=0, end_ms=0, research_permission=permit, closed_before_ms=30000)
        self.assertEqual(execute_frozen_strategy(d, frozen, 'BTCUSDT', start_ms=0, end_ms=0,
                                                 research_permission=permit, closed_before_ms=10**9).output, 1)
        other = StrategyDefinition('other', '1', d.requirements, Count, enabled=False)
        with self.assertRaises(ValueError):
            execute_frozen_strategy(other, frozen, 'BTCUSDT', research_permission=permit, closed_before_ms=10**9)

    def test_permit_requires_reason_and_rejects_forged_fingerprint(self):
        d = StrategyDefinition('count', '1', REQ, Count, enabled=False)
        for reason in ('', '   ', 'x' * 257, None):
            with self.assertRaises(ValueError):
                ResearchExecutionPermit.for_strategy(d, reason=reason)
        forged = ResearchExecutionPermit('count', '1', '0' * 64, 'forged')
        with self.assertRaises(ValueError):
            require_execution_permission(d, forged)
        require_execution_permission(StrategyDefinition('count', '1', REQ, Count), None)

    def test_direct_permit_rejects_malformed_reason_and_stale_identity(self):
        d = StrategyDefinition('count', '1', REQ, Count, enabled=False)
        valid = ResearchExecutionPermit.for_strategy(d, reason='x' * 256)
        frozen = self.frozen([candle(0)])
        before = Count.calls
        cases = [
            ResearchExecutionPermit(valid.strategy_id, valid.version, valid.fingerprint, reason)
            for reason in ('x' * 257, None, b'offline', 17)
        ]
        cases.extend((
            ResearchExecutionPermit(valid.strategy_id, 'stale', valid.fingerprint, valid.reason),
            ResearchExecutionPermit(valid.strategy_id, valid.version, '0' * 64, valid.reason),
        ))
        for permit in cases:
            with self.subTest(permit=permit), self.assertRaisesRegex(ValueError, 'disabled'):
                execute_frozen_strategy(d, frozen, 'BTCUSDT', start_ms=0, end_ms=0,
                                        research_permission=permit, closed_before_ms=10**9)
        self.assertEqual(Count.calls, before)
        self.assertEqual(execute_frozen_strategy(d, frozen, 'BTCUSDT', start_ms=0, end_ms=0,
                         research_permission=valid, closed_before_ms=10**9).output, 1)

    def test_strict_timeframe_and_closed_window(self):
        self.assertEqual(step_ms('15m'), 900_000)
        for bad in ('0m', '1w', 'm', '1.5h', '123456m'):
            with self.assertRaises(ValueError):
                step_ms(bad)
        self.assertEqual(requirement_window(None, 1, 300_001, '1m', 180_000), (60_000, 120_000))

    def test_unfrozen_store_is_refused(self):
        class Live:
            pass
        with self.assertRaisesRegex(RuntimeError, 'snapshot'):
            execute_frozen_strategy(DEFINITION, Live(), 'BTCUSDT', closed_before_ms=10**9)


class HandoffTests(unittest.TestCase):
    def test_runner_seals_real_input_record(self):
        record = only_record(produce())
        self.assertEqual(record['metrics'], {'sum': 4})
        self.assertEqual(record['producer'], 'math')
        self.assertEqual(record['input_snapshot'][0]['rows'][0]['open_time'], 0)
        self.assertEqual(record['dataset']['coverage'], 'COMPLETE')
        self.assertIs(record['execution_authority'], False)
        self.assertEqual(record['api_version'], {'major': 1, 'minor': 1})
        self.assertIsNone(validate(record))

    def test_legacy_strattester_producer_still_validates_but_unknown_does_not(self):
        record = only_record(produce())
        record['producer'] = 'strattester'
        self.assertIsNone(validate(rehash(record)))
        record['producer'] = 'grid'
        self.assertEqual(validate(rehash(record)), 'IDENTITY_INVALID')

    def test_tampered_record_is_rejected(self):
        record = only_record(produce())
        record['metrics']['sum'] = 999
        self.assertEqual(validate(record), 'RECEIPT_INVALID')

    def test_owned_runner_cannot_bypass_disabled_strategy_permission(self):
        disabled = StrategyDefinition('disabled', '1', REQ, SumStrategy, enabled=False)
        results = Results()
        with self.assertRaisesRegex(ValueError, 'permission'):
            execute_owned(disabled, History([candle(0), candle(60000)]), 'BTCUSDT', 0, 60000, results, **META)
        self.assertEqual(results.begun, [])
        permit = ResearchExecutionPermit.for_strategy(disabled, reason='disposable receipt test')
        self.assertEqual(only_record(produce(disabled, research_permission=permit))['metrics'], {'sum': 4})

    def test_lease_loss_prevents_completion(self):
        results = Results()
        with self.assertRaisesRegex(RuntimeError, 'PUBLICATION_FENCED'):
            execute_owned(DEFINITION, History([candle(0), candle(60000)]), 'BTCUSDT', 0, 60000, results,
                          lease_validator=lambda: False, closed_before_ms=999999, **META)
        self.assertEqual(results.complete, {})
        self.assertEqual(len(results.aborted), 1)

    def test_rehashed_invalid_row_is_not_a_valid_record(self):
        record = copy.deepcopy(only_record(produce()))
        record['input_snapshot'][0]['rows'][0]['close'] = True
        self.assertEqual(validate(rehash(record)), 'DATA_QUALITY_INVALID')

    def test_rehashed_unsupported_or_invalid_aggregate_rows_are_rejected(self):
        for dataset in ('public_trades', 'invented_dataset'):
            record = only_record(produce())
            entry = record['input_snapshot'][0]
            entry['dataset'] = dataset
            record['dataset']['datasets'][0]['dataset'] = dataset
            for row in entry['rows']:
                row.update(buy_volume=-9, sell_volume=True, turnover=-1, trade_count=-10)
            self.assertEqual(validate(rehash(record)), 'DATA_QUALITY_INVALID')

    def test_gap_offgrid_identity_and_quality_fail_closed_before_execution(self):
        cases = {
            'gap': [candle(0)],
            'offgrid': [candle(1), candle(60000)],
            'identity': [candle(0), candle(60000, symbol='ETHUSDT')],
            'quality': [candle(0), candle(60000, close=-5, low=-5)],
            'incomplete': [candle(0), candle(60000, complete=0)],
        }
        for name, rows in cases.items():
            with self.subTest(name), self.assertRaises(ValueError):
                produce(rows=rows)

    def test_frozen_input_is_detached_from_adapter_rows(self):
        rows = [candle(0), candle(60000)]
        frozen, payload = freeze_inputs(DEFINITION, History(rows), 'BTCUSDT', 0, 60000)
        rows[0]['close'] = 999
        self.assertEqual(payload[0]['rows'][0]['close'], 2)
        self.assertIsInstance(frozen, FrozenDatasets)
        with self.assertRaises(ValueError):
            frozen.iter_candles('ETHUSDT', '1m')

    def test_freeze_wrong_cardinality_refuses_before_copy_or_iteration(self):
        class Unwalkable(list):
            def __iter__(self):
                raise AssertionError('wrong-sized sequence must not be walked')

        class SizedHistory:
            def __init__(self, count):
                self.rows = Unwalkable([None] * count)

            def frozen_rows(self, *args):
                return self.rows

        for count in (0, 2):
            with self.subTest(count=count), self.assertRaisesRegex(ValueError, 'GAP'):
                freeze_inputs(DEFINITION, SizedHistory(count), 'BTCUSDT', 0, 0)
        frozen, _ = freeze_inputs(DEFINITION, History([candle(0)]), 'BTCUSDT', 0, 0)
        self.assertTrue(frozen.validate_range('BTCUSDT', 'candles', '1m', 0, 0, 60000))

    def test_freeze_invalid_bounds_refuse_before_adapter_read(self):
        for start, end in ((False, 0), (60000, 0), (-60000, 0), (0, 2**53)):
            history = History([candle(0)])
            with self.subTest(start=start, end=end), self.assertRaisesRegex(ValueError, 'BOUNDS_INVALID'):
                freeze_inputs(DEFINITION, history, 'BTCUSDT', start, end)
            self.assertEqual(history.calls, 0)

    def test_receipt_mutation_cannot_change_sealed_snapshot(self):
        frozen, payload = freeze_inputs(DEFINITION, History([candle(0), candle(60000)]),
                                        'BTCUSDT', 0, 60000)
        payload[0]['rows'][0]['close'] = -1
        payload[0]['rows'][0]['open_time'] = 1
        self.assertTrue(frozen.validate_range('BTCUSDT', 'candles', '1m', 0, 60000, 60000))
        self.assertEqual(execute_frozen_strategy(DEFINITION, frozen, 'BTCUSDT',
                         start_ms=0, end_ms=60000, closed_before_ms=999999).output, {'sum': 4})
        with self.assertRaises(TypeError):
            frozen.entries[('candles', '1m')]['times'] = ()
        with self.assertRaises(AttributeError):
            frozen.entries = {}

    def test_memory_store_snapshot_preserves_complete_rollup_and_is_detached(self):
        store = MemoryMarketStore().add_candles(
            [Candle('BTCUSDT', '1m', i * 60000, 1, 2, 1, 2, 1)
             for i in range(3)])
        d = StrategyDefinition('rollup', '1', (DataRequirement('candles', ('3m',)),), SumStrategy)
        frozen, payload = freeze_inputs(d, store, 'BTCUSDT', 0, 0)
        store.add_candles([Candle('BTCUSDT', '1m', 120000, 1, 9, 1, 9, 1)])
        c = next(frozen.iter_candles('BTCUSDT', '3m'))
        self.assertEqual((c.close, c.volume, c.complete), (2, 3, True))
        self.assertEqual(execute_frozen_strategy(d, frozen, 'BTCUSDT', start_ms=0,
                         end_ms=0, closed_before_ms=999999).output, {'sum': 2})
        self.assertEqual(payload[0]['rows'][0]['turnover'], None)

    def test_aggregate_snapshot_does_not_fabricate_event_history_or_turnover(self):
        store = MemoryMarketStore().add_rows('BTCUSDT', 'public_trade_aggregates', [
            dict(open_time=0, buy_volume=1, sell_volume=0, turnover=2, trade_count=1)])
        d = StrategyDefinition('agg', '1', (DataRequirement('public_trade_aggregates', ('1m',)),), Count)
        frozen, payload = freeze_inputs(d, store, 'BTCUSDT', 0, 0)
        payload[0]['rows'][0]['buy_volume'] = -1
        row = next(frozen.iter_public_trade_aggregates('BTCUSDT', '1m'))
        row['buy_volume'] = 99
        self.assertEqual(next(frozen.iter_public_trade_aggregates('BTCUSDT', '1m'))['buy_volume'], 1)
        self.assertTrue(frozen.validate_range('BTCUSDT', 'public_trade_aggregates', '1m', 0, 0, 60000))
        with self.assertRaisesRegex(ValueError, 'DATASET_ADAPTER_UNAVAILABLE'):
            store.frozen_rows('BTCUSDT', 'public_trades', '1m', 0, 0)
        store.add_rows('BTCUSDT', 'public_trade_aggregates', [
            dict(open_time=0, buy_volume=1, sell_volume=0, turnover=None, trade_count=1)])
        with self.assertRaisesRegex(ValueError, 'GAP'):
            freeze_inputs(d, store, 'BTCUSDT', 0, 0)

    def test_unsupported_dataset_and_bindings_are_refused(self):
        for kwargs in ({'checkpoint': object()}, {'parameters': {'x': 1}}):
            with self.assertRaises(ValueError):
                produce(**kwargs)
        ob = StrategyDefinition('ob', '1', (DataRequirement('orderbook_l2', ('1m',)),), SumStrategy)
        with self.assertRaisesRegex(ValueError, 'DATASET_ADAPTER_UNAVAILABLE'):
            produce(ob)


class SnapshotRosterAdmissionTests(unittest.TestCase):
    def test_duplicate_window_reads_once(self):
        definition = StrategyDefinition('dup', '1', (
            DataRequirement('candles', ('1m', '1m')),
            DataRequirement('candles', ('1m',))), SumStrategy)
        history = History([candle(0)])
        frozen, payload = freeze_inputs(definition, history, 'BTCUSDT', 0, 0)
        self.assertEqual(history.calls, 1)
        self.assertEqual(len(payload), 1)
        self.assertEqual(next(frozen.iter_candles('BTCUSDT', '1m')).close, 2)

    def test_invalid_later_descriptor_refuses_before_first_read(self):
        for req, reason in (
            (DataRequirement('orderbook_l2', ('1m',)), 'DATASET_ADAPTER_UNAVAILABLE'),
            (DataRequirement('candles', ('bad',)), 'TIMEFRAME_INVALID'),
        ):
            with self.subTest(req=req):
                definition = StrategyDefinition('invalid-roster', '1', REQ + (req,), SumStrategy)
                history = History([candle(0)])
                with self.assertRaisesRegex(ValueError, reason):
                    freeze_inputs(definition, history, 'BTCUSDT', 0, 0)
                self.assertEqual(history.calls, 0)

    def test_distinct_windows_retained(self):
        class MultiHistory:
            def __init__(self):
                self.calls = []

            def frozen_rows(self, symbol, dataset, tf, start, end):
                self.calls.append((dataset, tf))
                return [candle(0, timeframe=tf)]

        definition = StrategyDefinition('distinct', '1', (
            DataRequirement('candles', ('1m', '2m')),), SumStrategy)
        history = MultiHistory()
        _, payload = freeze_inputs(definition, history, 'BTCUSDT', 0, 0)
        self.assertEqual(history.calls, [('candles', '1m'), ('candles', '2m')])
        self.assertEqual([x['timeframe'] for x in payload], ['1m', '2m'])

    def test_cancelled_owned_execution_refuses_before_adapter(self):
        history, results = History([candle(0)]), Results()
        with self.assertRaisesRegex(RuntimeError, 'CANCELLED'):
            execute_owned(DEFINITION, history, 'BTCUSDT', 0, 0, results,
                          closed_before_ms=60000, cancelled=lambda: True, **META)
        self.assertEqual(history.calls, 0)
        self.assertEqual(results.begun, [])
        self.assertEqual(results.complete, {})

    def test_cancel_after_adapter_before_row_walk(self):
        class Unwalkable(list):
            def __iter__(self):
                raise AssertionError('cancelled adapter result must not be walked')

        class CancelHistory:
            calls = 0

            def frozen_rows(self, *args):
                self.calls += 1
                return Unwalkable([candle(0)])

        history, results = CancelHistory(), Results()
        with self.assertRaisesRegex(RuntimeError, 'CANCELLED'):
            execute_owned(DEFINITION, history, 'BTCUSDT', 0, 0, results,
                          closed_before_ms=60000, cancelled=lambda: history.calls > 0, **META)
        self.assertEqual(history.calls, 1)
        self.assertEqual(results.begun, [])
        self.assertEqual(results.complete, {})


class TimedPaperAdapterTests(unittest.TestCase):
    """Reuse I's independent oracle through actual frozen owned execution."""

    def make_request(self, prices):
        from test_i_causal_suffix import fixture
        request = fixture(prices)
        rows = [candle(r['event_start_ms'], **r) for r in request.pop('rows')]
        return request, rows

    def execute_timed(self, request, rows, results):
        class TimedStrategy:
            def run_context(self, context, checkpoint=None):
                return context.timed_history(request)

        definition = StrategyDefinition('timed-fixture', '1', REQ, TimedStrategy)
        decision = len(rows) * 60000
        return execute_owned(
            definition, History(rows), 'BTCUSDT', 0, decision - 60000,
            results, closed_before_ms=decision, clock_ms=lambda: decision,
            **dict(META, source_identity='fixture'))

    def test_unfitted_suffix_preserves_forecast_through_owned_adapter(self):
        import math
        import hashlib
        from test_i_causal_suffix import fixture, oracle, canonical
        prefix = [100 + i * .125 for i in range(30)]
        query = [300., 301., 302., 303.]
        series = (prefix + [180.] * 35 + query,
                  prefix + [300., 301., 302., 303., 500.] * 7 + query)
        outputs = []
        for prices in series:
            request, rows = self.make_request(prices)
            results = Results()
            output = self.execute_timed(request, rows, results).output
            record = only_record(results)
            self.assertIsNone(validate(record))
            self.assertEqual(record['metrics'], output)
            self.assertEqual(output['source']['identity'], record['dataset']['source_identity'])
            self.assertEqual(output['source']['source_revision'], record['source_revision'])
            self.assertIs(record['execution_authority'], False)
            self.assertTrue(math.isclose(output['forecast'], oracle(prices, 30),
                                         rel_tol=1e-12, abs_tol=1e-12))
            self.assertEqual(output['request_digest'],
                             hashlib.sha256(canonical(fixture(prices))).hexdigest())
            self.assertEqual(output['forecast_target_event_end_ms'],
                             request['decision_ms'] + 60000)
            self.assertEqual(output['source_authenticity'], 'NOT_EVALUATED_BY_MATH')
            for key in ('execution_authority', 'training_authorized', 'trading_authorized'):
                self.assertIs(output[key], False)
            outputs.append((output, record))
        a, b = outputs
        self.assertEqual(a[0]['forecast'], b[0]['forecast'])
        self.assertNotEqual(a[0]['volatility'], b[0]['volatility'])
        self.assertNotEqual(a[0]['prefix_digest'], b[0]['prefix_digest'])
        self.assertNotEqual(a[1]['dataset']['fingerprint'], b[1]['dataset']['fingerprint'])

    def test_future_or_missing_row_clock_never_publishes(self):
        for change, reason in (
            (lambda q, r: r[-1].update(available_at_ms=q['decision_ms'] + 1),
             'FEATURE_LOOKAHEAD'),
            (lambda q, r: r[-1].pop('available_at_ms'), 'TIMED_ROW_BINDING'),
            (lambda q, r: r[-1].update(event_start_ms=r[-1]['open_time'] - 60000),
             'TIMED_ROW_BINDING'),
            (lambda q, r: q.update(decision_ms=q['decision_ms'] + 60000),
             'TIMED_REQUEST_BINDING'),
            (lambda q, r: q.update(rows=[]), 'TIMED_REQUEST_BINDING'),
        ):
            with self.subTest(reason=reason):
                request, rows = self.make_request([100 + i * .125 for i in range(69)])
                change(request, rows)
                results = Results()
                with self.assertRaisesRegex(ValueError, reason):
                    self.execute_timed(request, rows, results)
                self.assertEqual(results.complete, {})
                self.assertEqual(results.begun, results.aborted)


    def test_timed_source_mismatch_refused_before_evaluator(self):
        from unittest.mock import patch
        for change in (
            lambda q: q['source'].update(identity='other-source'),
            lambda q: q['source'].update(source_revision='b' * 40),
            lambda q: q['market'].update(market_type='spot'),
        ):
            with self.subTest(change=change):
                request, rows = self.make_request([100 + i * .125 for i in range(69)])
                change(request)
                results = Results()
                with patch('history_contract.evaluate_timed_request',
                           side_effect=AssertionError('mismatch reached evaluator')) as evaluator:
                    with self.assertRaisesRegex(ValueError, 'TIMED_SOURCE_BINDING'):
                        self.execute_timed(request, rows, results)
                    evaluator.assert_not_called()
                self.assertEqual(results.complete, {})
                self.assertEqual(results.begun, results.aborted)

    def test_timed_context_without_owned_binding_refuses(self):
        request, rows = self.make_request([100 + i * .125 for i in range(69)])
        from math_paper.research_execution import FrozenStrategyContext
        from unittest.mock import patch
        frozen, _ = freeze_inputs(DEFINITION, History(rows), 'BTCUSDT',
                                  0, request['decision_ms'] - 60000)
        context = FrozenStrategyContext(frozen, 'BTCUSDT', 0,
                                        request['decision_ms'] - 60000, REQ,
                                        closed_before_ms=request['decision_ms'])
        with patch('history_contract.evaluate_timed_request',
                   side_effect=AssertionError('unbound context reached evaluator')) as evaluator:
            with self.assertRaisesRegex(ValueError, 'TIMED_SOURCE_BINDING_UNAVAILABLE'):
                context.timed_history(request)
            evaluator.assert_not_called()


if __name__ == '__main__':
    unittest.main()
