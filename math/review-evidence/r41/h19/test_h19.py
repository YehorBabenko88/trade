import unittest,json
from fractions import Fraction
from decimal import Decimal,localcontext
from h19_candidate import *
from types import SimpleNamespace
import donor_statistics,donor_portfolio,donor_resampling

def row(i='a',**kw):
    return dict(dict(id=i,symbol='BTC',strategy_id='s',currency='USDT',gross='10',gross_basis='REFERENCE',fees='1',funding='2',slippage='1',entry_ms=0,exit_ms=10,entry_sequence=0,exit_sequence=1,reserve='60'),**kw)
def funding_event(**kw):
    return dict(dict(source='grid',revision='r',event_id='e',settlement_ms=5,available_ms=6,instrument='BTC',currency='USDT',amount_unit='USDT',raw_sha256='a'*64,amount='-2'),**kw)
def reconcile(a,b,**kw):
    return reconcile_funding(a,b,**dict(dict(instrument='BTC',currency='USDT',entry_ms=0,exit_ms=10,evaluation_ms=12,schedule_available_ms=11),**kw))
def legacy(r):
    md={k:float(r[k]) for k in ('mae','mfe','r_multiple') if k in r};md.update(symbol=r['symbol'],strategy_id=r['strategy_id'])
    return SimpleNamespace(net_pnl=float(net(r,r['currency'])),gross_pnl=float(components(r,r['currency'])[1]),fees=float(r['fees']),entry_time=r['entry_ms'],exit_time=r['exit_ms'],metadata=md)
class Tests(unittest.TestCase):
    def test_exact(self):
        with localcontext() as c:
            c.prec=80
            expected=Decimal('1000000000000000')-Decimal('999999999999999.999999999999999999')
        with localcontext() as c:
            c.prec=3
            actual=net(row(gross='1000000000000000',fees='999999999999999.999999999999999999',funding='0',slippage='0'),'USDT')
        self.assertEqual(actual,Fraction(expected))
    def test_funding(self): self.assertEqual(net(row(funding='-2'),'USDT'),10)
    def test_missing(self):
        r=row();del r['funding'];self.assertRaises(KeyError,net,r,'USDT')
    def test_units(self): self.assertRaises(ValueError,net,row(),'USD')
    def test_gross_no_double_slip(self):
        self.assertEqual(net(row(gross='100',fees='2',funding='1',slippage='3'),'USDT'),94)
        self.assertEqual(net(row(gross='97',gross_basis='FILL',fees='2',funding='1',slippage='3'),'USDT'),94)
    def test_funding_roster(self):
        e=funding_event();self.assertEqual(reconcile([e],[e]),dict(amount=Fraction(-2),coverage='NOT_ATTESTED'))
        self.assertRaises(ValueError,reconcile,[e],None)
        self.assertRaises(ValueError,reconcile,[e],[])
        self.assertRaises(ValueError,reconcile,[e,e],[e])
        self.assertRaises(ValueError,reconcile,[e],[funding_event(amount='2')])
        self.assertRaises(ValueError,reconcile,[e],[e],schedule_available_ms=12)
    def test_funding_trade_binding(self):
        e=funding_event(); self.assertEqual(check_trade_funding(row(funding='-2'),[e],[e],evaluation_ms=12,schedule_available_ms=11),dict(net=Fraction(10),coverage='NOT_ATTESTED'))
        self.assertRaises(ValueError,check_trade_funding,row(),[e],[e],evaluation_ms=12,schedule_available_ms=11)
        self.assertRaises(ValueError,reconcile,[e,funding_event(revision='other')],[e])
        self.assertRaises(ValueError,reconcile,[e],[funding_event(raw_sha256='b'*64)])
        self.assertRaises(ValueError,reconcile,[funding_event(amount_unit='USD')],[e])
    def test_funding_boundaries(self):
        e=funding_event(settlement_ms=10,available_ms=10)
        self.assertEqual(reconcile([e],[e])['amount'],0)
        self.assertEqual(reconcile([],[])['coverage'],'NOT_ATTESTED')
    def test_empty(self):
        s=statistics([],'USDT');self.assertIsNone(s['expectancy']);self.assertIsNone(s['avg_mae']);self.assertEqual(s['profit_factor_status'],'UNDEFINED')
    def test_metrics(self):
        s=statistics([row(mae='0',mae_unit='USDT',mfe='2',mfe_unit='USDT',r_multiple='1',r_multiple_unit='ratio'),row('b',gross='0',exit_sequence=2),row('c',gross='0',exit_sequence=3)],'USDT');self.assertEqual((s['avg_mae'],s['avg_mfe'],s['avg_r_multiple'],s['avg_holding_ms'],s['max_consecutive_losses'],s['mae_count']),(0,2,1,10,2,1))
        self.assertRaises(ValueError,statistics,[row(mae='1')],'USDT')
    def test_pf(self):
        s=statistics([row()],'USDT');self.assertEqual(s['profit_factor_status'],'UNBOUNDED');self.assertIsNone(s['profit_factor']);self.assertEqual(json.dumps({'pf':s['profit_factor']},allow_nan=False),'{"pf": null}')
    def test_donor_statistics_parity(self):
        rs=[row(mae='1',mae_unit='USDT',mfe='2',mfe_unit='USDT',r_multiple='1',r_multiple_unit='ratio'),row('b',gross='0',entry_ms=10,exit_ms=20,mae='1',mae_unit='USDT',mfe='2',mfe_unit='USDT',r_multiple='1',r_multiple_unit='ratio')]
        old=donor_statistics.evaluate_trades([legacy(r) for r in rs]);new=statistics(rs,'USDT')
        for k in ('trades','wins','losses','win_rate','gross_pnl','net_pnl','fees','expectancy','profit_factor','max_drawdown','avg_mae','avg_mfe','avg_r_multiple','avg_holding_ms','max_consecutive_losses'): self.assertAlmostEqual(float(new[k]),getattr(old,k))
    def test_portfolio(self): self.assertEqual(portfolio([row(),row('b',symbol='ETH',entry_sequence=1,exit_sequence=2)],'USDT','100')['rejected'],('b',))
    def test_touch(self):
        rs=[row(),row('b',entry_ms=10,exit_ms=20,entry_sequence=2)]
        self.assertEqual(portfolio(rs,'USDT','100')['accepted'],('a','b'))
        old=donor_portfolio.build_portfolio([legacy(r) for r in rs],donor_portfolio.PortfolioPolicy(100));self.assertEqual(portfolio(rs,'USDT','100')['capital'],old.final_capital[('BTC','s')])
    def test_same_clock_ambiguous(self): self.assertRaises(ValueError,portfolio,[row(),row('b',symbol='ETH')],'USDT','100')
    def test_bootstrap(self):
        self.assertEqual(bootstrap(['2','2'],10),(2,2,2))
        old=donor_resampling.bootstrap_expectancy([1,2,4],iterations=30,seed=17);new=bootstrap(['1','2','4'],30,17)
        for a,b in zip(new,(old.lower,old.mean,old.upper)): self.assertAlmostEqual(float(a),b)
    def test_bootstrap_refusal(self):
        for xs,c in [(['NaN'],'0.95'),(['1'],'1.5')]: self.assertRaises(ValueError,bootstrap,xs,10,0,c)
    def test_windows(self):
        w=walk_forward_windows(0,100,4,2)[0];self.assertEqual(w,(0,20,22,40))
        def r(d,l,a):return dict(decision_ms=d,label_end_ms=l,label_available_ms=a)
        train,test=split_fold([r(1,2,3),r(19,20,20),r(20,21,21),r(22,23,24),r(39,40,40)],w)
        self.assertEqual((len(train),len(test)),(1,1))
        self.assertEqual(split_fold([r(1,2,3),r(22,23,24)],w)[0],train)
    def test_existing_fitter_seam(self):
        w=walk_forward_windows(0,100,4,2)[0]
        def r(d,l,a,v):return dict(decision_ms=d,label_end_ms=l,label_available_ms=a,value=v)
        def fit(rs):return tuple(x['value'] for x in rs)
        def evaluate(m,rs):return m,tuple(x['value'] for x in rs)
        a=evaluate_entry_windows([r(1,2,3,7),r(22,23,24,1)],[w],fit=fit,evaluate=evaluate)
        b=evaluate_entry_windows([r(1,2,3,7),r(22,23,24,999)],[w],fit=fit,evaluate=evaluate)
        self.assertEqual(a[0]['result'][0],b[0]['result'][0]);self.assertNotEqual(a,b)
        self.assertEqual(evaluate_entry_windows([], [w],fit=fit,evaluate=evaluate)[0]['status'],'UNAVAILABLE')
    def test_bootstrap_downgrade(self):
        self.assertEqual(bootstrap_screen('KEEP',['0','0']),'NEEDS_MORE_DATA')
        self.assertEqual(bootstrap_screen('REJECT',['2','2']),'REJECT')
    def test_order_refusal(self): self.assertRaises(ValueError,statistics,[row(),row('b')],'USDT')
    def test_cap(self): self.assertRaises(ValueError,bounded,range(20001))
if __name__=='__main__': unittest.main()
