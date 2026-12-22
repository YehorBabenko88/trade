import sys, pathlib, hashlib, random, json
from decimal import Decimal as D, localcontext, Context, ROUND_DOWN
from fractions import Fraction as F
from importlib.metadata import version
root=pathlib.Path(sys.argv[1]).resolve(); sys.path.insert(0,str(root))
import market_math as m, market_compute_api as a
assert version('math-sdk')=='0.1.1.dev41'
for mod,sha in [(m,'a2c00a79cda7eef2bfbae9de0d5f94b102bf3c4d'),(a,'f163f596e4381d50102139ac9aaed1d475478de5')]:
 p=pathlib.Path(mod.__file__); assert p.is_relative_to(root)
 b=p.read_bytes(); assert hashlib.sha1(b'blob '+str(len(b)).encode()+b'\0'+b).hexdigest()==sha
M=10**38-1; rng=random.Random(14596)
def value():
 n=rng.randrange(1,39); return D(f'{rng.randrange(10**(n-1),10**n)}e{rng.randrange(-30,31)}')
def oracle(p,t,mode):
 p,t=F(p),F(t); q=p//t; lo,hi=q*t,(q+1)*t
 if p-lo < hi-p: return lo
 if p-lo > hi-p: return hi
 return hi if mode=='half_up' or q%2 else lo
maxprice=D(f'{M}e30'); edges=[(maxprice,D(f'{c}e{e}')) for e in range(-30,31) for c in (1,2,3,7,10**37,10**38-2,M)]
carry=(maxprice,D('6'+'0'*37+'e30'))
ties=[(D(p),D(t)) for p,t in [('0.5','1'),('1.5','1'),('2.5','1'),('0.049','0.1'),('0.051','0.1'),('2.500','1.00'),('1e-30','3e-30'),('1e30','2e30')]]
pairs=[(value(),value()) for _ in range(10000)]+edges+[carry]+ties
source={'snapshot_sha256':'0'*64,'as_of_ms':0,'units':{'price':'quote/base','volume':'base'}}
def op(p,t):return {'operation':'price_bucket','input':{'price':str(p),'tick':str(t)}}
def request(ops):return {'schema':a.SCHEMA,'execution_authority':False,'source':source,'operations':ops}
def canon(req):return json.dumps(req,sort_keys=True,separators=(',',':'),ensure_ascii=True,allow_nan=False).encode()
maxima=[0,0,-9999]; count=0; sdk=0
for i in range(0,len(pairs),256):
 batch=pairs[i:i+256]; req=request([op(p,t) for p,t in batch]); before=canon(req)
 with localcontext(Context(prec=3,rounding=ROUND_DOWN)):
  result=a.compute_batch(req)
  assert result['execution_authority'] is False and result['trading_authorized'] is False and result['provenance']=='CALLER_SUPPLIED_UNATTESTED'
  assert result['request_sha256']==hashlib.sha256(before).hexdigest() and canon(req)==before and result['source']==source
  for (p,t),row in zip(batch,result['results'],strict=True):
   v=D(row['value']); assert row['unit']=='quote/base' and row['operation']=='price_bucket'
   assert F(v)==oracle(p,t,'half_up') and v.as_tuple().exponent==t.as_tuple().exponent and not v.is_signed()
   for mode in ('half_up','half_even'):
    direct=m.price_bucket(p,t,rounding=mode); assert F(direct)==oracle(p,t,mode) and direct.as_tuple().exponent==t.as_tuple().exponent and not direct.is_signed()
    if mode=='half_up':assert str(direct)==row['value']
    sdk+=1
   ds=len(v.as_tuple().digits); chars=len(row['value']); adj=v.adjusted(); assert ds<=98 and chars<=99 and adj<=68
   maxima=[max(x,y) for x,y in zip(maxima,[ds,chars,adj])];count+=1
assert maxima==[98,99,68]
assert m.price_bucket(*carry).adjusted()==68
# SDK-only (not HTTP/API) wider domain, including coefficient alignment up to 2128 digits.
wide=[(D('9'*128+'e1000'),D('1e-1000')),(D('9'*128+'e1000'),D('6'+'0'*127+'e1000')),(D('1e-1000'),D('9'*128+'e1000')),(D('5e-1000'),D('2e-1000'))]
for p,t in wide:
 for mode in ('half_up','half_even'):
  v=m.price_bucket(p,t,rounding=mode);assert F(v)==oracle(p,t,mode) and v.as_tuple().exponent==t.as_tuple().exponent
# inverse valid prefix followed by denied operation: error and nonmutation.
invalid=['0','-0','-1','NaN','Infinity','1e31','1e-31','1'*39,1,'']
neg=0
for key in ('price','tick'):
 for value_ in invalid:
  bad=op(D(1),D(1));bad['input'][key]=value_;req=request([op(D(1),D(1)),bad]);before=canon(req)
  try:a.compute_batch(req)
  except ValueError:neg+=1
  else:raise AssertionError((key,value_))
  assert canon(req)==before
for args,kwargs in [((D('1e1001'),D(1)),{}),((D(1),D('1e-1001')),{}),((D('1'*129),D(1)),{}),((D(1),D('1'*129)),{}),((D(1),D(1)),{'rounding':'floor'}),((D(0),D(1)),{}),((D(1),D(0)),{})]:
 try:m.price_bucket(*args,**kwargs)
 except ValueError:neg+=1
 else:raise AssertionError((args,kwargs))
# Deliberate alternate-rounding control; actual installed SDK, not a production-code mutation.
mutants=sum(F(m.price_bucket(p,t,rounding='half_even'))!=oracle(p,t,'half_up') for p,t in ties)
assert mutants==4,mutants
print(json.dumps({'api':count,'sdk':sdk,'wide_sdk':len(wide)*2,'inverse':neg,'alternate_rounding_detected':mutants,'max_digits_chars_adjusted':maxima,'batches':(count+255)//256,'seed':14596,'platform':sys.platform,'status':'PASS'},sort_keys=True))
