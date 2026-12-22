import copy
import unittest
from research_ml import FeatureRow
from research_ml_market_features import attach_external_series, attach_live_microstructure
from math_paper.contracts import DataRequirement, StrategyDefinition
from math_paper.research_handoff import freeze_inputs, execute_owned, validate
from test_research_execution_handoff import History, Results, candle, META, only_record, rehash

class CandleTimes:
    def run(self, candles, checkpoint=None):
        return {'times': [c.open_time for c in candles]}

class CausalRegressions(unittest.TestCase):
    def row(self, decision=100):
        return FeatureRow(decision, 1, 1, {'base': 0.})

    def test_unordered_rows_refused(self):
        with self.assertRaises(ValueError):
            attach_live_microstructure((self.row(100), self.row(50)),
                [{'known_at':90, 'maturity_ms':90, 'bid':100., 'ask':101.}])

    def test_observation_clocks_propagated(self):
        out = attach_external_series((self.row(),), funding=[{'known_at':90,'maturity_ms':95,'rate':.01}])[0]
        self.assertEqual((out.feature_available_hi_ms,out.feature_maturity_ms),(90,95))

    def test_strict_decision_boundary(self):
        for clocks in ({'known_at':100,'maturity_ms':90},{'known_at':90,'maturity_ms':100}):
            out=attach_external_series((self.row(),),funding=[dict(clocks,rate=.01)])[0]
            self.assertNotIn('funding_rate',out.values)

    def test_missing_and_invalid_source_clocks_refused(self):
        for observation in ({'known_at':90,'rate':.01}, {'known_at':True,'maturity_ms':90,'rate':.01},
                            {'known_at':90,'maturity_ms':-1,'rate':.01}):
            with self.assertRaises(ValueError):
                attach_external_series((self.row(),),funding=[observation])

    def test_nonfinite_and_bool_values_refused(self):
        for value in (float('nan'),float('inf'),True,1e308):
            with self.assertRaises(ValueError):
                attach_external_series((self.row(),),funding=[{'known_at':90,'maturity_ms':90,'rate':value}])

    def test_optional_future_candle_is_never_executed_or_published(self):
        definition=StrategyDefinition('optional','1',(DataRequirement('candles',('1m',),False),),CandleTimes)
        results=Results()
        with self.assertRaises(ValueError):
            execute_owned(definition,History([candle(60000)]),'BTCUSDT',60000,60000,results,
                          closed_before_ms=30000,clock_ms=lambda:60000,**META)
        self.assertFalse(results.complete)

    def test_frozen_reads_honor_subwindow(self):
        definition=StrategyDefinition('times','1',(DataRequirement('candles',('1m',)),),CandleTimes)
        frozen,_=freeze_inputs(definition,History([candle(0),candle(60000)]),'BTCUSDT',0,60000)
        self.assertEqual([x.open_time for x in frozen.iter_candles('BTCUSDT','1m',start_ms=60000,end_ms=60000)],[60000])

    def test_completion_must_cover_last_bar_close(self):
        from test_research_execution_handoff import produce
        record=only_record(produce())
        record['completed_at_ms']=record['dataset']['end_ms']
        self.assertEqual(validate(rehash(record)),'COMPLETION_INVALID')

    def test_microstructure_declared_clocks_and_finite_values(self):
        snapshot={'known_at':90,'maturity_ms':95,'bid':100.,'ask':101.}
        out=attach_live_microstructure((self.row(),),[snapshot])[0]
        self.assertEqual((out.feature_available_hi_ms,out.feature_maturity_ms),(90,95))
        for value in (float('nan'),float('inf'),True,1e308):
            with self.subTest(value=value), self.assertRaises(ValueError):
                attach_live_microstructure((self.row(),),[dict(snapshot,bid=value)])

    def test_optional_direct_execution_clips_future_window(self):
        from math_paper.research_execution import execute_frozen_strategy
        definition=StrategyDefinition('optional-direct','1',(DataRequirement('candles',('1m',),False),),CandleTimes)
        frozen,_=freeze_inputs(definition,History([candle(60000)]),'BTCUSDT',60000,60000)
        result=execute_frozen_strategy(definition,frozen,'BTCUSDT',start_ms=60000,end_ms=60000,closed_before_ms=30000)
        self.assertEqual(result.output,{'times':[]})

    def test_derived_overflow_refused(self):
        observations=[{'known_at':90,'maturity_ms':90,'value':1e-300},
                      {'known_at':91,'maturity_ms':91,'value':1e100}]
        with self.assertRaises(ValueError):
            attach_external_series((self.row(),),open_interest=observations)

    def test_invalid_base_clocks_and_numeric_values_refused(self):
        for row in (FeatureRow(100,100,1,{}),FeatureRow(True,0,0,{}),
                    FeatureRow(100,1,1,{'value':True})):
            with self.assertRaises(ValueError):
                attach_external_series((row,))
