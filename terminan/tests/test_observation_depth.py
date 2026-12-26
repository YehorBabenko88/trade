"""Depth, tape window and tick size of /api/observations for the DOM ladder."""
import http.client
import random
import unittest
from contextlib import closing
from unittest.mock import patch

from terminan import data
from test_control import FakeGrid, terminan


def grid_body(bids, asks):
    return {'schema': 'grid.market.observations.v1', 'symbol': 'BTCUSDT', 'execution_authority': False,
            'book': {'t': 1, 'bids': bids, 'asks': asks}, 'trades': []}


def levels(start, step, n):
    return [[f'{start + i * step:.1f}', str(i + 1)] for i in range(n)]


class DepthTests(unittest.TestCase):
    def setUp(self):
        data.reset_caches()

    def fetch(self, body, rows=None, **kw):
        calls = []

        def grid_get(path, **params):
            calls.append((path, params))
            if path == 'instruments':
                if rows is None:
                    raise data.GridUnavailable('down')
                return {'instruments': rows}
            return body
        with patch.object(data, 'grid_endpoint', return_value='configured'), patch.object(data, 'grid_get', side_effect=grid_get):
            return data.observations('BTCUSDT', **kw), calls

    def test_default_depth_is_fifty_best_levels_first_whatever_the_order(self):
        bids, asks = levels(99, -0.1, 120), levels(101, 0.1, 120)
        random.Random(3).shuffle(bids); random.Random(4).shuffle(asks)
        result, calls = self.fetch(grid_body(bids, asks))
        book = result['book']
        self.assertEqual((len(book['bids']), len(book['asks']), result['depth']), (50, 50, 50))
        self.assertEqual(book['bids'][0][0], '99.0')
        self.assertEqual(book['asks'][0][0], '101.0')
        self.assertEqual([float(x[0]) for x in book['bids']], sorted((float(x[0]) for x in book['bids']), reverse=True))
        self.assertEqual([float(x[0]) for x in book['asks']], sorted(float(x[0]) for x in book['asks']))
        self.assertEqual(calls[0], ('observations', {'symbol': 'BTCUSDT', 'seconds': 60}))

    def test_requested_depth_and_tape_window(self):
        result, calls = self.fetch(grid_body(levels(99, -0.1, 200), levels(101, 0.1, 200)), depth=200, seconds=300)
        self.assertEqual((len(result['book']['bids']), len(result['book']['asks'])), (200, 200))
        self.assertEqual(calls[0][1]['seconds'], 300)
        result, _ = self.fetch(grid_body(levels(99, -0.1, 30), levels(101, 0.1, 30)), depth=5)
        self.assertEqual(result['book']['bids'], [['99.0', '1'], ['98.9', '2'], ['98.8', '3'], ['98.7', '4'], ['98.6', '5']])

    def test_bounds_are_refused_before_grid_is_asked(self):
        for kw in ({'depth': 0}, {'depth': 201}, {'depth': '5'}, {'depth': True}, {'depth': 2.0},
                   {'seconds': 0}, {'seconds': 601}, {'seconds': '60'}):
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                self.fetch(grid_body([], []), **kw)

    def test_a_grid_side_above_the_hard_bound_is_refused(self):
        with self.assertRaises(data.GridUnavailable):
            self.fetch(grid_body(levels(99, -0.1, 201), levels(101, 0.1, 1)))

    def test_tick_size_comes_from_the_instrument_list(self):
        body = grid_body(levels(99, -0.1, 3), levels(101, 0.1, 3))
        self.assertEqual(self.fetch(body, rows=[{'symbol': 'BTCUSDT', 'tick_size': '0.10'}])[0]['tick_size'], '0.1')
        data.reset_caches()
        self.assertEqual(self.fetch(body, rows=[{'symbol': 'BTCUSDT', 'tick_size': 0.0001}])[0]['tick_size'], '0.0001')
        for bad in ('NaN', '0', '-1', None, True, 'x', [1]):
            data.reset_caches()
            with self.subTest(bad=bad):
                self.assertIsNone(self.fetch(body, rows=[{'symbol': 'BTCUSDT', 'tick_size': bad}])[0]['tick_size'])
        data.reset_caches()
        self.assertIsNone(self.fetch(body, rows=[{'symbol': 'ETHUSDT', 'tick_size': '0.01'}])[0]['tick_size'])
        data.reset_caches()
        # Grid's instrument list down: the book is still served, without a tick.
        result, _ = self.fetch(body, rows=None)
        self.assertEqual((result['tick_size'], len(result['book']['bids'])), (None, 3))

    def test_not_configured_carries_depth(self):
        with patch.object(data, 'grid_endpoint', return_value=None):
            result = data.observations('BTCUSDT', depth=7)
        self.assertEqual((result['state'], result['depth'], result['tick_size']), ('NOT_CONFIGURED', 7, None))


class DepthHttpTests(unittest.TestCase):
    def test_depth_query_is_bounded_and_passed_through(self):
        seen = []

        def fake(symbol, depth, seconds):
            seen.append((symbol, depth, seconds))
            return {'state': 'OBSERVED', 'depth': depth}
        with FakeGrid().serve(), terminan() as (client, _), patch.object(data, 'observations', side_effect=fake):
            self.assertEqual(client.get('/api/observations?symbol=BTCUSDT')[0], 200)
            self.assertEqual(client.get('/api/observations?symbol=BTCUSDT&depth=200&seconds=120')[1]['depth'], 200)
            for bad in ('depth=abc', 'depth=-1', 'depth=1e3', 'seconds=x', 'depth=1&depth=2'):
                with self.subTest(bad=bad):
                    self.assertEqual(client.get('/api/observations?symbol=BTCUSDT&' + bad)[0], 400)
        self.assertEqual(seen, [('BTCUSDT', 50, 60), ('BTCUSDT', 200, 120)])

    def test_out_of_range_depth_is_400(self):
        with FakeGrid().serve(), terminan() as (client, _), patch.object(data, 'grid_endpoint', return_value=None):
            self.assertEqual(client.get('/api/observations?symbol=BTCUSDT&depth=50')[0], 200)
            for bad in ('depth=0', 'depth=201', 'seconds=0', 'seconds=601'):
                with self.subTest(bad=bad):
                    status, body, _ = client.get('/api/observations?symbol=BTCUSDT&' + bad)
                    self.assertEqual(status, 400)
                    self.assertIn('invalid', body['error'])

    def test_reads_need_a_loopback_host_or_the_access_token(self):
        with FakeGrid().serve(), terminan() as (client, _), patch.object(data, 'grid_endpoint', return_value=None):
            status, body, _ = client.request('GET', '/api/observations?symbol=BTCUSDT&depth=200', headers={'Host': 'evil.example:8765'})
        self.assertEqual((status, body), (403, {'error': 'HOST_NOT_LOOPBACK'}))

    def test_the_ladder_module_is_served(self):
        with FakeGrid().serve(), terminan() as (client, _):
            with closing(http.client.HTTPConnection('127.0.0.1', client.port, timeout=10)) as c:
                c.request('GET', '/static/dom_ladder.js')
                r = c.getresponse()
                body = r.read()
                self.assertEqual(r.status, 200)
                self.assertIn('javascript', r.getheader('Content-Type'))
                self.assertIn(b'export function aggregate', body)
            with closing(http.client.HTTPConnection('127.0.0.1', client.port, timeout=10)) as c:
                c.request('GET', '/static/terminal.js')
                self.assertIn(b"import * as D from './dom_ladder.js'", c.getresponse().read())


if __name__ == '__main__':
    unittest.main()
