"""Exact A40 legacy lane, V26 and full Math kernel. Quotes are fixtures only."""
import asyncio, hashlib, os, pathlib, struct, sys, unittest, weakref
from decimal import Decimal
from unittest.mock import patch
ROOT=pathlib.Path(__file__).parent
sys.path.insert(0,str(ROOT/os.getenv('TARGET','post')))
import full_operation_v16 as outer
import meta_admission_v18 as meta
import orderflow_metrics as flow
from math_resource_budget import BudgetCounter, BudgetLimits, BudgetExceeded
L=(1000000,1000000,1000000,16777216,262144)
BOOT=(11,3,2,64,5); SRC=b's'*32; ATT=b'a'*32; CTX=b'c'*32
ROWS=tuple((100+i,100+i,100+i,2048+i,64+i) for i in range(10))
KERNEL=(3,2,1,128,16)
P2_PY=1024
class D(Decimal): pass

def envelope(ctx):
    p=bytearray(b'V26.p0-p9.constituents.v1\0'+SRC+ATT)
    p.extend(struct.pack('>11Q',*L,*BOOT,BOOT[3]))
    for i,row in enumerate(ROWS): p.extend(struct.pack('>BB5Q',i,int(i==4),*row))
    p.extend(struct.pack('>H',len(outer.KINDS)))
    for k in outer.KINDS: p.extend(bytes((len(k),))+k.encode())
    parts=[(*row,0,row[3]-P2_PY,P2_PY,0,0,0,0,0,0) if i==2 else (*row,0,0,row[3],0,0,0,0,0,0) for i,row in enumerate(ROWS)]
    return outer.FORMAT.pack(outer.MAGIC,SRC,ATT,hashlib.sha256(p).digest(),ctx,*BOOT,*(n for row in parts for n in row))

def admit(c, quote=None, dispose=None, attempt=ATT):
    return outer.admit(c,bootstrap=BOOT,source=SRC,attempt=attempt,owner_context=CTX,
                       authenticated_quote=quote or (lambda n:envelope(CTX)),
                       dispose_rejected=dispose or (lambda a,c:None))

class Ownership(unittest.TestCase):
    def reject_foreign(self,c):
        before=c.snapshot(); effect=c.effect_live_bytes(); calls=[]
        try: phase=c.phase_usage()
        except ValueError: phase=None
        with self.assertRaisesRegex(ValueError,'COUNTER_NOT_FRESH'):
            admit(c,lambda n:calls.append('quote'),lambda a,c:calls.append('dispose'),b'b'*32)
        self.assertEqual(c.snapshot(),before); self.assertEqual(c.effect_live_bytes(),effect)
        if phase is not None: self.assertEqual(c.phase_usage(),phase)
        self.assertEqual(calls,[])
    def test_active_p0_and_p4_no_effect(self):
        for phase in (0,4):
            with self.subTest(phase=phase):
                c=BudgetCounter(BudgetLimits(*L)); d=admit(c)
                if phase==4:
                    c.close_bound_phase(0,d)
                    for i in (1,2,3): c.prepay_bound_phase(i,d); c.close_bound_phase(i,d)
                    c.begin_bound_constituent_phase(4,d)
                self.reject_foreign(c)
                c.charge('other',ops=1); c.close_bound_phase(phase,d)
    def test_reentrant_quote_before_binding_no_effect(self):
        c=BudgetCounter(BudgetLimits(*L))
        def quote(n): self.reject_foreign(c); return envelope(CTX)
        d=admit(c,quote); c.close_bound_phase(0,d)
    def test_closed_failed_and_dirty_unbound_refused(self):
        for state in ('completed','failed','dirty','released','zero_new_kind'):
            with self.subTest(state=state):
                c=BudgetCounter(BudgetLimits(*L))
                if state=='completed':
                    d=admit(c); c.close_bound_phase(0,d)
                    for i in range(1,10):
                        (c.begin_bound_constituent_phase if i==4 else c.prepay_bound_phase)(i,d); c.close_bound_phase(i,d)
                elif state=='failed':
                    with self.assertRaises(BudgetExceeded): c.charge('other',ops=L[0]+1)
                elif state=='dirty': c.charge('other',ops=1)
                elif state=='released': c.reserve_memory(1); c.release_memory(1)
                else: c.charge('unbound.extra',ops=0)
                self.reject_foreign(c)
    def test_non_counter_no_disposal(self):
        calls=[]
        with self.assertRaisesRegex(TypeError,'EXISTING_V26_REQUIRED'):
            admit(object(),lambda n:calls.append('quote'),lambda a,c:calls.append('dispose'))
        self.assertEqual(calls,[])
    def test_fresh_refusal_still_owns_disposal(self):
        c=BudgetCounter(BudgetLimits(*L)); calls=[]
        with self.assertRaisesRegex(ValueError,'QUOTE_SIZE'):
            admit(c,lambda n:b'',lambda a,x:calls.append((a,x)))
        self.assertEqual(calls,[(ATT,c)]); self.assertEqual(c.snapshot()['ops'],BOOT[0])

class Projection(unittest.TestCase):
    def run_case(self,cancel=None):
        c=BudgetCounter(BudgetLimits(*L)); self.c=c; self.disposal=[]; self.during=None; self.at_iterator=None
        ctx=meta.context_for_count(CTX,1,KERNEL,1,1)
        def stream():
            self.at_iterator=c.effect_live_bytes()
            v=D('2'); self.ref=weakref.ref(v); yield flow.Trade(0,Decimal(1),v,'buy')
            if cancel=='P2': raise asyncio.CancelledError('during projection')
        def dispose(a,x):
            self.assertEqual(a,ATT); self.assertIs(x,c)
            self.disposal.append((c.snapshot(),c.effect_live_bytes(),self.ref() is not None))
        original=meta._calculate_records
        def observe(rows,initial):
            self.during=(c.snapshot(),c.effect_live_bytes(),self.ref() is not None)
            if cancel=='P4': raise asyncio.CancelledError('after debit')
            return original(rows,initial)
        with patch.object(meta,'_calculate_records',observe):
            return meta.run_review(c,bootstrap=BOOT,source=SRC,attempt=ATT,owner_context=CTX,count=1,bound_context=ctx,authenticated_quote=lambda n:envelope(ctx),resolver=stream,dispose_rejected=dispose,kernel_cost=KERNEL,iterator_ops=1,next_ops=1)
    def test_p2_custody_during_real_p4_no_double_debit(self):
        result=self.run_case(); self.assertEqual(result.trade_count,1)
        snap,effect,retained=self.during
        self.assertTrue(retained); self.assertEqual(effect,BOOT[3]+P2_PY+KERNEL[3]); self.assertEqual(self.at_iterator,BOOT[3]+P2_PY)
        paid=tuple(map(sum,zip(BOOT,KERNEL,*(ROWS[i] for i in range(10) if i!=4))))
        self.assertEqual(tuple(self.c.snapshot()[k] for k in outer.KEYS),paid)
        self.assertEqual(self.c.effect_live_bytes(),effect); self.assertFalse(self.disposal)
    def test_cancel_after_p4_debit_keeps_projection_and_paid_hold(self):
        with self.assertRaisesRegex(asyncio.CancelledError,'after debit'): self.run_case(cancel='P4')
        self.assertEqual(len(self.disposal),1); snap,effect,retained=self.disposal[0]
        self.assertTrue(retained); self.assertTrue(snap['failed'])
        self.assertEqual(effect,BOOT[3]+P2_PY+KERNEL[3])
        self.assertEqual(snap['live_bytes'],self.during[0]['live_bytes']); self.assertEqual(snap,self.c.snapshot())
    def test_cancel_during_projection_keeps_p2_custody(self):
        with self.assertRaisesRegex(asyncio.CancelledError,'during projection'): self.run_case(cancel='P2')
        self.assertIsNone(self.during); self.assertEqual(len(self.disposal),1)
        snap,effect,retained=self.disposal[0]
        self.assertTrue(retained); self.assertTrue(snap['failed'])
        self.assertEqual(effect,BOOT[3]+P2_PY); self.assertEqual(self.at_iterator,effect)
        self.assertEqual(snap,self.c.snapshot())
if __name__=='__main__': unittest.main(verbosity=2)
