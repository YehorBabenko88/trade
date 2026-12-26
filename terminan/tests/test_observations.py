import json
import unittest
from unittest.mock import Mock, patch
from terminan import data


class GridDocumentTests(unittest.TestCase):
    def test_grid_http_validates_the_document_identity_by_route(self):
        routes = {
            "history": ("schema", "math.backtest.market-history.v1"),
            "observations": ("schema", "grid.market.observations.v1"),
            "paper-input": ("schema", "grid.paper-input.v1"),
            "candles": ("api", "grid.market.v1"),
        }
        with patch.dict("os.environ", {"TERMINAN_GRID_URL": "http://127.0.0.1:8765"}), \
                patch.object(data.http.client, "HTTPConnection") as constructor:
            response = Mock(status=200)
            constructor.return_value.getresponse.return_value = response
            for route, (key, identity) in routes.items():
                with self.subTest(route=route):
                    body = {key: identity}
                    response.read.return_value = json.dumps(body).encode()
                    self.assertEqual(data.grid_get(route), body)
                    response.read.return_value = b'{"api":"unrelated.api.v1","schema":"unrelated.document.v1"}'
                    with self.assertRaises(data.GridUnavailable):
                        data.grid_get(route)
            # Grid's history document v2 (per-candle quality) is accepted as well.
            body = {"schema": "math.backtest.market-history.v2"}
            response.read.return_value = json.dumps(body).encode()
            self.assertEqual(data.grid_get("history"), body)


class ObservationsTests(unittest.TestCase):
    def body(self):
        return {'schema':'grid.market.observations.v1','symbol':'BTCUSDT','execution_authority':False,
                'book':{'t':1,'bids':[['99','1']],'asks':[['101','2']]},
                'trades':[{'id':'one','t':2,'p':'100','v':'1','side':'Buy'}]}

    def test_normalized_values_and_unknown_coverage(self):
        with patch.object(data,'grid_endpoint',return_value='configured'),patch.object(data,'grid_get',return_value=self.body()):
            result=data.observations('BTCUSDT')
        self.assertEqual(result['trades'][0]['p'],'100')
        self.assertEqual(result['coverage'],'UNKNOWN')

    def fetch(self,body):
        with patch.object(data,'grid_endpoint',return_value='configured'),patch.object(data,'grid_get',return_value=body):
            return data.observations('BTCUSDT')

    def test_crossed_book_is_refused(self):
        body=self.body();body['book']['bids'][0][0]='102'
        with self.assertRaises(data.GridUnavailable):self.fetch(body)

    def test_nonfinite_or_malformed_levels_are_dropped_and_counted(self):
        # An invalid level never reaches the UI, but it no longer blanks the book.
        for bad in (['NaN','1'],['Infinity','1'],['0','1'],['99','-1'],['99'],'99',None,[True,'1']):
            with self.subTest(bad=bad):
                body=self.body();body['book']['bids']=[bad,['98','4']]
                result=self.fetch(body)
                self.assertEqual(result['book']['bids'],[['98','4']])
                self.assertEqual(result['book']['asks'],[['101','2']])
                self.assertEqual((result['dropped_levels'],result['dropped_trades']),(1,0))
                self.assertEqual(result['trades'][0]['id'],'one')

    def test_malformed_executions_are_dropped_and_counted(self):
        good=self.body()['trades'][0]
        bad_rows=[None,'x',{**good,'id':''},{**good,'side':'buy'},{**good,'t':-1},{**good,'t':1.5},
                  {**good,'p':'NaN'},{**good,'v':'0'},{**good,'p':True}]
        body=self.body();body['trades']=[*bad_rows,good]
        result=self.fetch(body)
        self.assertEqual([t['id'] for t in result['trades']],['one'])
        self.assertEqual((result['dropped_trades'],result['dropped_levels']),(len(bad_rows),0))
        self.assertEqual(result['state'],'OBSERVED')
        body=self.body();body['trades']=[None]
        self.assertEqual(self.fetch(body)['trades'],[])

    def test_envelope_stays_strict(self):
        for mutate in (lambda b:b.update(trades='x'),lambda b:b.update(trades=[None]*201),
                       lambda b:b.update(book=[]),lambda b:b['book'].update(bids=[['1','1']]*201),
                       lambda b:b['book'].update(t=-1)):
            body=self.body();mutate(body)
            with self.assertRaises(data.GridUnavailable):self.fetch(body)

    def test_grid_clock_ages_pass_through(self):
        result=self.fetch({**self.body(),'book_age_ms':1500,'trades_age_ms':700})
        self.assertEqual((result['book_age_ms'],result['trades_age_ms']),(1500,700))
        result=self.fetch(self.body())
        self.assertEqual((result['book_age_ms'],result['trades_age_ms']),(None,None))
        for bad in (-1,1.5,'5',True):
            with self.assertRaises(data.GridUnavailable):self.fetch({**self.body(),'book_age_ms':bad})


class CoverageTests(unittest.TestCase):
    def fetch(self,body):
        with patch.object(data,'grid_endpoint',return_value='configured'),patch.object(data,'grid_get',return_value=body):
            return data.observations('BTCUSDT')

    def body(self,**extra):
        return {**ObservationsTests.body(self),**extra}

    def test_grid_verdicts_pass_through(self):
        result=self.fetch(self.body(coverage='CONTINUOUS',capture={'reason':None,'covered_until_ms':5,'segment':'x'}))
        self.assertEqual((result['coverage'],result['capture']),('CONTINUOUS',{'reason':None,'covered_until_ms':5}))
        result=self.fetch(self.body(coverage='GAP',capture={'reason':'missing_batches'}))
        self.assertEqual((result['coverage'],result['capture']['reason']),('GAP','missing_batches'))

    def test_unknown_values_are_refused(self):
        for bad in ({'coverage':'COMPLETE'},{'coverage':'CONTINUOUS','capture':{}},
                    {'coverage':'CONTINUOUS','capture':{'covered_until_ms':True}}):
            with self.assertRaises(data.GridUnavailable):self.fetch(self.body(**bad))

    def test_continuous_paper_input_must_not_carry_a_gap(self):
        def body(events):
            return {'schema':'grid.paper-input.v1','execution_authority':False,'coverage':'CONTINUOUS',
                    'capture':{'covered_until_ms':9},'request':{'schema':'terminan.paper.replay.v1','events':events}}
        with patch.object(data,'grid_get',return_value=body([{'kind':'trade'}])):
            self.assertEqual(data.paper_input('BTCUSDT')['coverage'],'CONTINUOUS')
        with patch.object(data,'grid_get',return_value=body([{'kind':'gap'}])):
            with self.assertRaises(data.GridUnavailable):data.paper_input('BTCUSDT')
