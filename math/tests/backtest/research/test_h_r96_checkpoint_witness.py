import copy, hashlib, json, math, sys, tempfile, unittest
from fractions import Fraction
from pathlib import Path
from math_backtest.research import organism_checkpoint as cp, timescale_memory as tm, structural_state_graph as sg
from math_backtest.research.organism_controller import ScientificOrganismController as Org

class H96(unittest.TestCase):
    def graph(self, counts, prior):
        g=sg.StructuralStateGraph(prior_strength=prior)
        for i,n in enumerate(counts):g._edges['A',str(i)]=n
        f=g.forecast('A'); exact=Fraction(prior); den=sum(counts)+len(counts)*exact
        self.assertEqual(f.samples,sum(counts)); self.assertEqual(len(f.ranked),len(counts))
        for key,p,n in f.ranked:
            self.assertEqual(n,counts[int(key)])
            expected=float((n+exact)/den)
            self.assertTrue(math.isclose(p,expected,rel_tol=2e-15,abs_tol=0), (key,p,expected))
        self.assertTrue(math.isclose(math.fsum(x[1] for x in f.ranked),1.,rel_tol=2e-15))
        self.assertTrue(math.isfinite(f.entropy) and 0<=f.confidence<=1)
    def test_graph_subnormal(self): self.graph((10**323,1,2),math.ulp(0.))
    def test_graph_underflow(self): self.graph((10**400,1,2),math.ulp(0.))
    def test_graph_huge_prior_and_count(self): self.graph((10**400,10**399,10**308),sys.float_info.max)
    def test_graph_ordinary(self): self.graph((2,3,7),.125)
    def test_graph_scaled_finite(self): self.graph((2,3,7),sys.float_info.max)
    def test_finite_memory_roundtrip(self):
        for score in [0.,sys.float_info.max,-sys.float_info.max,math.ulp(0.),-math.ulp(0.)]:
            with self.subTest(score=score), tempfile.TemporaryDirectory() as d:
                src=Org(); dst=Org(); p=Path(d)/'state.json'
                for _ in range(16):src.timescale_memory.add('A',score,'R')
                sha=cp.save_checkpoint(src,p); self.assertEqual(cp.load_checkpoint(dst,p),sha)
                self.assertEqual(cp.export_state(src),cp.export_state(dst))
                a=src.timescale_memory; b=dst.timescale_memory
                self.assertEqual(a.state('A','R'),b.state('A','R'))
                self.assertEqual(a.reactive_modifier('A','R'),b.reactive_modifier('A','R'))
                x=b.consolidation_candidate('A','R'); self.assertTrue(x is not None and math.isfinite(x))
                self.assertEqual(x,a.consolidation_candidate('A','R'))
    def test_policy_sign_flip_refused(self):
        def make(decay):return Org(timescale_memory=tm.MultiTimescaleMemory(short_decay=decay,regime_decay=decay,long_decay=decay))
        src=make(.1); dst=make(.99)
        for o in [src,dst]:
            for v in [1.,-1.]:o.timescale_memory.add('A',v,'R')
        a=src.timescale_memory.reactive_modifier('A','R'); b=dst.timescale_memory.reactive_modifier('A','R')
        self.assertLess(a,0);self.assertGreater(b,0)
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'source.json';q=Path(d)/'other.json';s=cp.save_checkpoint(src,p);t=cp.save_checkpoint(dst,q)
            print('POLICY',a,b,'equal_digest',s==t,flush=True)
            before=cp.export_state(dst); raw=p.read_bytes()
            try:cp.load_checkpoint(dst,p)
            except ValueError:
                self.assertEqual(cp.export_state(dst),before);self.assertEqual(p.read_bytes(),raw);return
            self.assertEqual(dst.timescale_memory.reactive_modifier('A','R'),a,'accepted same histories with opposite signed response')
    def test_invalid_regime_save_atomic(self):
        with tempfile.TemporaryDirectory() as d:
            src=Org(); p=Path(d)/'state.json';cp.save_checkpoint(src,p);before=p.read_bytes()
            src.timescale_memory._regime['A','R'].append(float('nan'))
            with self.assertRaises(ValueError):cp.save_checkpoint(src,p)
            self.assertEqual(p.read_bytes(),before)
    def test_invalid_consolidation_no_mutation(self):
        m=tm.MultiTimescaleMemory()
        for _ in range(16):m.add('A',0.,'R')
        # Corrupt regime only; valid lifetime history remains neutral.
        m._regime['A','R'].append(float('nan'))
        before=tuple(m._regime['A','R']); before_ids=set(m._regime)
        try: result=m.consolidation_candidate('A','R')
        except ValueError: result=None
        self.assertEqual(tuple(m._regime['A','R']),before);self.assertEqual(set(m._regime),before_ids)
        self.assertIsNone(result,'NaN disagreement must not authorize finite lifetime consolidation')
    def test_restore_factory_isolation(self):
        src=Org();dst=Org(); old=dst.timescale_memory
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'state.json';cp.save_checkpoint(src,p);cp.load_checkpoint(dst,p)
        self.assertIsNot(old,dst.timescale_memory)
        # Diagnostic of factory binding, not a claim that policy mutation is supported.
        old.windows=(2,3,4)
        new=dst.timescale_memory;new.add('fresh',1.,'R')
        self.assertEqual((new._short['fresh'].maxlen,new._regime['fresh','R'].maxlen,new._long['fresh'].maxlen),new.windows)

if __name__=='__main__':
    print(sys.version,flush=True)
    for mod in (cp,tm,sg):
        path=Path(mod.__file__); data=path.read_bytes(); print(path,hashlib.sha1(b'blob '+str(len(data)).encode()+b'\0'+data).hexdigest(),flush=True)
    unittest.main(verbosity=2)
