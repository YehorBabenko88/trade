import math
from copy import deepcopy
import pytest
from math_backtest.research.scientific_geometry import OnlineStandardizer, StreamingProjection3D, ScientificGeometryEngine
from math_backtest.research.scientific_surfaces import PolynomialSurfaceTracker

NAMES=('a','b','c','d')
def row(i):
    return {k:v for k,v in zip(NAMES,(float(i),float(i*i%13),float(i%5),float(i%7-3)))}

def test_standardizer_past_only_and_frozen():
    s=OnlineStandardizer(3)
    assert s.transform_then_update([0.0])==[0.0] and not s.ready
    assert s.transform_then_update([2.0])==[0.0] and not s.ready
    assert s.transform_then_update([4.0])==pytest.approx([3/math.sqrt(2)]) and s.ready
    assert (s.n,s.mu,s.m2)==(3,[2.0],[8.0])
    assert s.transform_then_update([10.0])==[4.0]
    assert s.transform_then_update([-2.0])==[-2.0]
    assert (s.n,s.mu,s.m2)==(3,[2.0],[8.0])

def test_projection_uses_previous_axes_and_freezes():
    p=StreamingProjection3D(4,freeze_after=3)
    z=[1.,2.,3.,4.]
    a=deepcopy(p.axes)
    assert p.project_then_update(z)==tuple(sum(v*w for v,w in zip(z,q)) for q in a)
    assert p.axes!=a and not p.ready
    for z in ([2.,-1.,4.,3.],[3.,5.,-2.,1.]):
        a=deepcopy(p.axes)
        assert p.project_then_update(z)==tuple(sum(v*w for v,w in zip(z,q)) for q in a)
    assert p.ready and p.n==3
    a=deepcopy(p.axes)
    z=[99.,-21.,6.,40.]
    assert p.project_then_update(z)==tuple(sum(v*w for v,w in zip(z,q)) for q in a)
    assert p.axes==a and p.n==3

def test_surface_warmup_boundary_and_past_only_threshold():
    e=ScientificGeometryEngine(NAMES,warmup=4)
    for i in range(1,5):
        p=e.ingest('A',i,row(i)); assert len(p.vector)==4 and len(p.projection3d)==3
        assert 'A' not in e.surface2 and 'A' not in e.surface3
        assert e.diagnostics('A')['projection_ready']==(i==4)
    for i in range(5,35):
        e.ingest('A',i,row(i)); d=e.diagnostics('A')
        assert len(e.surface2['A'].points)==i-4
        assert d['surface_quadratic']['ready']==(i>=25)
        assert not d['surface_cubic']['ready']
    e.ingest('A',35,row(35)); d=e.diagnostics('A')
    assert d['surface_quadratic']['ready'] and d['surface_cubic']['ready']
    assert d['research_epoch_samples']==4

def test_prefix_and_symbol_independence():
    a,b=ScientificGeometryEngine(NAMES,warmup=4),ScientificGeometryEngine(NAMES,warmup=4)
    for i in range(1,10):
        assert a.ingest('A',i,row(i))==b.ingest('A',i,row(i))
        b.ingest('B',i,row(100+i))
    assert a.diagnostics('A')==b.diagnostics('A')
    before=deepcopy(a.history['A']); axes=deepcopy(a.projections['A'].axes)
    a.ingest('A',10,row(1000)); b.ingest('A',10,row(2000))
    assert a.history['A'][:-1]==before and b.history['A'][:-1]==before
    assert a.projections['A'].axes==b.projections['A'].axes==axes

def test_invalid_quality_or_missing_feature_no_state_change():
    e=ScientificGeometryEngine(NAMES,warmup=4)
    e.ingest('A',1,row(1)); before=deepcopy(e.history)
    assert e.ingest('A',2,row(2),quality='BAD') is None
    assert e.ingest('A',3,{'a':0.0}) is None
    assert e.history==before and e.scalers['A'].n==1 and e.projections['A'].n==1

def test_default_window_and_surface_thresholds():
    t=PolynomialSurfaceTracker(2,window=32)
    for i in range(1,41):
        out=t.score_then_update((float(i%7),float(i%11),float(i%7+i%11)))
        assert out['ready']==(i>=21)
        assert len(t.points)==min(i,32)
