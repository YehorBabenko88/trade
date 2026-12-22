import hashlib,json,math,random,struct,sys
from fractions import Fraction as F
from pathlib import Path
root=Path(sys.argv[1]).resolve(); sys.path.insert(0,str(root))
import history_metric_core as c
p=Path(c.__file__); assert p.is_relative_to(root)
b=p.read_bytes(); assert hashlib.sha1(b'blob '+str(len(b)).encode()+b'\0'+b).hexdigest()=='ffe9ebb0d997f56c03f2006470bfa4e7eabd7556'
maxf=sys.float_info.max; maxsq=F(maxf)**2; tiny=math.ulp(0.)
def even(v):return not (struct.unpack('>Q',struct.pack('>d',v))[0]&1)
def squared(a,b):return sum(((F(x)-F(y))**2 for x,y in zip(a,b)),F(0))
def valid_round(v,s):
    if s==0:return v==0 and math.copysign(1,v)==1
    if not (0<v<=maxf and math.isfinite(v)):return False
    lo=(F(v)+F(math.nextafter(v,0.)))/2
    if s<lo*lo or (s==lo*lo and not even(v)):return False
    if v!=maxf:
        hi=(F(v)+F(math.nextafter(v,math.inf)))/2
        if s>hi*hi or (s==hi*hi and not even(v)):return False
    return True
rng=random.Random(1459603)
def rv():
    bits=rng.getrandbits(64)
    if (bits>>52)&2047==2047:bits^=1<<52
    return struct.unpack('>d',struct.pack('>Q',bits))[0]
pairs=[((0.,0.,0.),(.1,.1,.1)),((0.,0.,0.),(.1,.4,1.)),((0.,),(tiny,)),((0.,0.),(tiny,tiny)),((0.,),(maxf,)),((maxf,),(-maxf,)),((0.,0.),(maxf,tiny)),((0.,0.),(1e200,1e200)),((0.,0.),(1e-200,1e-200)),((-0.,),(0.,)),((0.,)*256,(tiny,)*256)]
for i in range(1200):
    n=(1,2,3,7,16)[i%5];pairs.append((tuple(rv() for _ in range(n)),tuple(rv() for _ in range(n))))
for i in range(800):
    n=(1,2,3,7)[i%4];pairs.append((tuple(rng.uniform(-10,10) for _ in range(n)),tuple(rng.uniform(-10,10) for _ in range(n))))
counts={'positive':0,'overflow':0,'legacy_ulp_disagree':0,'rounded_contact_true_exact_false':0,'one_ulp_low_rejected':0,'one_ulp_high_rejected':0,'invalid':0}; witness=[]
for a,b in pairs:
    s=squared(a,b)
    if s>maxsq:
        try:c.checked_distance(a,b)
        except ValueError as exc:assert str(exc)=='NUMERIC_OVERFLOW';counts['overflow']+=1
        else:raise AssertionError('overflow admitted')
        continue
    v=c.checked_distance(a,b);assert valid_round(v,s),(a,b,v)
    assert c.checked_distance(b,a).hex()==v.hex();counts['positive']+=1
    if v>0:
        assert not valid_round(math.nextafter(v,0.),s);counts['one_ulp_low_rejected']+=1
        if v<maxf:
            assert not valid_round(math.nextafter(v,math.inf),s);counts['one_ulp_high_rejected']+=1
    if s>F(v)**2:
        counts['rounded_contact_true_exact_false']+=1
    try:old=math.sqrt(sum((x-y)**2 for x,y in zip(a,b)))
    except OverflowError:old=math.inf
    if math.isfinite(old) and old!=v:counts['legacy_ulp_disagree']+=1
    if len(witness)<2:
        t=min(v,old);witness.append(dict(canonical=v.hex(),legacy_expression=old.hex(),threshold=t.hex(),canonical_contact=v<=t,legacy_contact=old<=t,exact_contact=s<=F(t)**2))
for a,b in [((),()),((1,), (1.,)),((True,), (1.,)),((math.nan,), (0.,)),((math.inf,), (0.,)),((1.,),(0.,0.)),((0.,)*257,(0.,)*257)]:
    try:c.checked_distance(a,b)
    except ValueError:counts['invalid']+=1
    else:raise AssertionError((a,b))
assert witness[0]['canonical_contact'] and not witness[0]['legacy_contact']
assert witness[1]['legacy_contact'] and not witness[1]['canonical_contact']
assert counts['rounded_contact_true_exact_false']>0
print(json.dumps({'counts':counts,'witnesses':witness,'seed':1459603,'total_pairs':len(pairs),'status':'PASS'},sort_keys=True))
