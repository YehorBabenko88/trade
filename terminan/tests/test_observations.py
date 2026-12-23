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

    def test_crossed_and_nonfinite_book_are_refused(self):
        for price in ('102','NaN','Infinity','0'):
            body=self.body();body['book']['bids'][0][0]=price
            with patch.object(data,'grid_endpoint',return_value='configured'),patch.object(data,'grid_get',return_value=body):
                with self.assertRaises(data.GridUnavailable):data.observations('BTCUSDT')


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
