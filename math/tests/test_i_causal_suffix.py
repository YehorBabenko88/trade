"""Math I: independent causal suffix oracle for timed Paper/Research handoff.

Installed CI must exercise the actual math-sdk process, not the checkout.
The non-isolated developer invocation permits an explicit source fallback.
This does not qualify the Paper/Research adapter or authenticated API by itself.
"""
import base64
import hashlib
import importlib.metadata
import importlib.util
import json
import math
import pathlib
import statistics
import subprocess
import sys
import tempfile
import unittest

MODULES = ('history_contract.py', 'history_nonlinear.py', 'history_timed_worker.py',
           'history_timeseries.py', 'history_worker.py')
ROOT = pathlib.Path(__file__).resolve().parents[1]

def canonical(x):
    return json.dumps(x, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()

def fixture(prices, train=30):
    rows=[]
    for i, v in enumerate(prices):
        start=i*60000; end=start+60000
        rows.append(dict(open=v, high=v+1, low=v-1, close=v, volume=3., event_start_ms=start,
            event_end_ms=end, source_event_start_ms=start+1, source_event_end_ms=end-2,
            available_at_ms=end, watermark_ms=end, revision='a'*64, source_receipt_hash='b'*64))
    return dict(schema='math.history.request.v1.1', dataset_id='c'*64, dataset_fingerprint='d'*64,
        source=dict(identity='fixture',source_revision='a'*40,epoch='fixture'),
        market=dict(venue='bybit',market_type='linear',symbol='BTCUSDT'), units=dict(price='USDT/BTC',volume='BTC'),
        rows=rows, decision_ms=len(rows)*60000, train_end_ms=train*60000, train_count=train,
        max_age_ms=60000, model_version='grid-frozen-analog-v1')

def oracle(prices, train):
    query=prices[-4:]
    candidates=[]
    for t in range(3,train-1):
        if len(prices)-1-t>10:
            candidates.append((math.dist(query,prices[t-3:t+1]), t, prices[t+1]))
    near=sorted(candidates,key=lambda x:(x[0],x[1]))[:20]
    if not near: return prices[-1]
    assert all(t+1<train for _,t,_ in near)
    weights=[1/(d+1e-12) for d,_,_ in near]
    return math.fsum(w*y for w,(_,_,y) in zip(weights,near))/math.fsum(weights)

def run(q):
    with tempfile.TemporaryDirectory() as cwd:
        spec = importlib.util.find_spec('history_timed_worker')
        checkout = ROOT / 'python/history_timed_worker.py'
        if sys.flags.isolated or (spec is not None and spec.origin is not None
                                  and pathlib.Path(spec.origin).resolve() != checkout.resolve()):
            command = [sys.executable, '-I', '-B', '-m', 'history_timed_worker']
        else:
            command = [sys.executable, '-I', '-S', '-B', str(checkout)]
        return subprocess.run(command, input=canonical(q), capture_output=True,
                              timeout=10, cwd=cwd)

def result(q):
    p=run(q)
    if p.returncode: raise AssertionError(p.stderr.decode())
    return json.loads(p.stdout)

class FrozenHistoryBoundary(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not sys.flags.isolated:
            return
        dist = importlib.metadata.distribution('math-sdk')
        records = {str(entry): entry for entry in dist.files or ()}
        for name in MODULES:
            entry = records.get(name)
            if entry is None or entry.hash is None or entry.hash.mode != 'sha256':
                raise AssertionError(f'missing installed RECORD digest: {name}')
            path = pathlib.Path(dist.locate_file(entry)).resolve()
            spec = importlib.util.find_spec(name.removesuffix('.py'))
            if spec is None or spec.origin is None or pathlib.Path(spec.origin).resolve() != path:
                raise AssertionError(f'installed origin mismatch: {name}')
            digest = base64.urlsafe_b64encode(hashlib.sha256(path.read_bytes()).digest()).decode().rstrip('=')
            if digest != entry.hash.value:
                raise AssertionError(f'installed RECORD digest mismatch: {name}')

    def test_independent_oracle(self):
        for seq in ([100+i*.125 for i in range(30)]+[300.,301.,302.,303.,500.]*7+[300.,301.,302.,303.],
                    [100+math.sin(i/3)+i/11 for i in range(70)], [100+float(i%7) for i in range(70)]):
            with self.subTest(length=len(seq)):
                r=result(fixture(seq)); self.assertTrue(math.isclose(r['forecast'],oracle(seq,30),rel_tol=1e-12,abs_tol=1e-12))
                d=[b-a for a,b in zip(seq,seq[1:])][-20:]
                self.assertTrue(math.isclose(r['volatility'],statistics.pstdev(d),rel_tol=1e-12,abs_tol=1e-12))
    def test_unfitted_suffix_perturbation(self):
        prefix=[100+i*.125 for i in range(30)]; query=[300.,301.,302.,303.]
        a=fixture(prefix+[180.]*35+query); b=fixture(prefix+[300.,301.,302.,303.,500.]*7+query)
        b['dataset_fingerprint']='e'*64
        r,s=result(a),result(b)
        self.assertEqual(r['forecast'],s['forecast'])
        self.assertNotEqual(r['prefix_digest'],s['prefix_digest'])
        self.assertNotEqual(r['volatility'],s['volatility'])
    def test_custody_and_clock(self):
        q=fixture([100+float(i%7) for i in range(70)]); r=result(q)
        self.assertEqual(r['request_digest'],hashlib.sha256(canonical(q)).hexdigest())
        self.assertEqual(r['prefix_digest'],hashlib.sha256(canonical(q['rows'])).hexdigest())
        self.assertEqual(r['forecast_target_event_end_ms'],q['decision_ms']+60000)
        self.assertEqual(r['train_count'],q['train_count'])
        for k in ('execution_authority','trading_authorized','training_authorized'): self.assertIs(r[k],False)
        self.assertEqual(r['source_authenticity'],'NOT_EVALUATED_BY_MATH')
    def test_refusals(self):
        changes=[lambda q:q.update(schema='math.history.request.v2'),
            lambda q:q.update(operation='spectral_band_power'),
            lambda q:q['rows'][-1].update(available_at_ms=q['decision_ms']+1),
            lambda q:q.update(train_end_ms=29*60000),
            lambda q:q['rows'].pop(31),
            lambda q:q.update(decision_ms=q['decision_ms']+60000)]
        for i,change in enumerate(changes):
            q=fixture([100+float(i%7) for i in range(70)]); change(q)
            with self.subTest(i=i):
                p=run(q); self.assertNotEqual(p.returncode,0); self.assertEqual(p.stdout,b'')

if __name__ == '__main__':
    unittest.main(verbosity=2)
