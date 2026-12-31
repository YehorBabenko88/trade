import unittest
import json
from pathlib import Path
from unittest.mock import patch
from terminan import strategy_view as sv
from test_data import FakeGrid, terminan_server


class ReplayWindow(unittest.TestCase):
    def setUp(self):
        sv.data.reset_caches()
        self.addCleanup(sv.data.reset_caches)

    def test_http_chain_forwards_only_read_token_and_overlap(self):
        doc=json.loads((Path(__file__).parent/'fixtures/strategy_view_fixture.json').read_text(encoding='utf-8'))
        fake=FakeGrid()
        original=fake.body
        def body(path,q):
            if path=='strategy-journal/trades':
                return {'schema':'grid.strategy-journal.v1','simulation':True,'trading_authorized':False,
                        'truncated':False,'trades':doc['raw_journal_trades'][:1]}
            return original(path,q)
        fake.body=body
        with fake.serve(token='read-replay'), terminan_server() as get:
            status,_,r=get('/api/strategy-view/replay?symbol=BTCUSDT&source=journal:legacy_grid&run=V&timeframe=1m&start_ms=0&end_ms=60000')
            self.assertEqual(status,200)
            self.assertTrue(r['complete'])
            self.assertFalse(r['trading_authorized'])
            from terminan.server import STATIC_FILES
            for name in ['strategy_replay.js','strategy_playback.js']:
                self.assertIn('/static/'+name,STATIC_FILES)
        self.assertTrue(all(token=='read-replay' for _,token in fake.requests))
        q=next(q for path,q in fake.queries if path=='strategy-journal/trades')
        self.assertEqual(q['overlap'],['true'])
        self.assertEqual(q['variant'],['V'])

    def test_bounded_validated_single_run(self):
        for args in [("", "1m", 0, 60000), ("V", "bad", 0, 60000), ("V", "1m", 0, 129*60000)]:
            with self.subTest(args=args), self.assertRaises(sv.Refused):
                sv.replay("BTCUSDT", "journal:legacy_grid", *args)

    def test_complete_frame_filters_candles_and_uses_overlap_for_open_positions(self):
        with patch.object(sv.data, "grid_endpoint", return_value="configured"), \
             patch.object(sv.data, "candles", return_value=[{"t":0},{"t":60000},{"t":120000}]), \
             patch.object(sv, "_journal_pages", return_value=([{"id":"x","entry_ms":1}],None)) as read:
            r=sv.replay("BTCUSDT","journal:legacy_grid","V","1m",60000,120000)
        self.assertTrue(r["complete"])
        self.assertFalse(r["trading_authorized"])
        self.assertEqual(r["candles"],[{"t":60000}])
        self.assertEqual(read.call_args.kwargs,{"overlap":True})

    def test_partial_trade_frame_is_explicit_and_never_used(self):
        with patch.object(sv.data,"grid_endpoint",return_value="configured"), \
             patch.object(sv,"_journal_pages",return_value=([{"entry_ms":1}],"SAME_MILLISECOND_PAGE")), \
             patch.object(sv.data,"candles",return_value=[]):
            r=sv.replay("BTCUSDT","journal:legacy_grid","V","1m",0,60000)
        self.assertFalse(r["complete"])
        self.assertEqual(r["trades"],[])

    def test_last_journal_page_over_budget_is_not_claimed_complete(self):
        raw=json.loads((Path(__file__).parent/'fixtures/strategy_view_fixture.json').read_text(encoding='utf-8'))['raw_journal_trades'][0]
        pages=[{'simulation':True,'trading_authorized':False,'truncated':True,
                'trades':[{**raw,'entry_ts_ms':x} for x in [9,8]]},
               {'simulation':True,'trading_authorized':False,'truncated':False,
                'trades':[{**raw,'entry_ts_ms':x} for x in [7,6]]}]
        with patch.object(sv.data,'strategy_journal',side_effect=pages):
            rows,reason=sv._journal_pages('BTCUSDT','legacy_grid','V',0,20,3)
        self.assertEqual(len(rows),3)
        self.assertEqual(reason,'MAX_TRADES')

    def test_scientific_source_cap_is_not_complete_history(self):
        run={'run_id':'V','direction':'long','trades':[{'entry_ts_ms':0,'exit_ts_ms':60000,'net_return_bps':2}]}
        with patch.object(sv.terminal,'strategy_history',return_value={'runs':[run],'truncated':True}):
            _,reason,_=sv._selection('BTCUSDT',sv._source('simulation'),'V',0,120000)
        self.assertEqual(reason,'SOURCE_HISTORY_LIMIT')
