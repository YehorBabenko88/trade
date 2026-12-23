import unittest
from unittest.mock import patch
from terminan import data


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
