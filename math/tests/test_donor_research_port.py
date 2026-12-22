"""Behavioural inverse witnesses: these run as test failures on the exact parent."""
import hashlib
import importlib.util
import ast
import json
import pathlib
import pytest


def test_offline_package_is_available():
    assert importlib.util.find_spec('math_research') is not None


def test_mean_and_ridge_are_continuous_return_regressors():
    from math_research.alphafold_training.baselines import MeanReturnBaseline, RidgeBaseline
    assert MeanReturnBaseline().fit([[0.],[1.]],[.1,.3]).predict([[99.]]) == pytest.approx([.2])
    predictions=RidgeBaseline(penalty=0.).fit([[0.],[1.],[2.]],[0.,1.,2.]).predict([[3.]])
    assert predictions==pytest.approx([3.],abs=1e-6)


def test_snapshot_oracle_binds_payload_bytes():
    from math_research.oracles.independent_snapshot_integrity import verify_snapshot_bytes
    data=b'actual bytes'
    digest=hashlib.sha256(data).hexdigest()
    assert verify_snapshot_bytes(data,digest)
    with pytest.raises(ValueError):
        verify_snapshot_bytes(data+b'changed',digest)


def test_mwi_three_class_model_is_numerical_only():
    from math_research.mwi_offline.evaluation import fit, probabilities
    rows=[{'label':label,'x':[float(i)]} for i,label in enumerate(('BREAKOUT','BOUNCE','TIMEOUT'))]
    model=fit(rows,'x')
    values=probabilities(model,[1.])
    assert len(values)==3 and sum(values)==pytest.approx(1)


def test_temporal_oracle_refuses_future_data():
    from math_research.oracles.independent_time_oracles import validate_candle
    assert validate_candle(0,10,10,10,10)
    with pytest.raises(ValueError):
        validate_candle(0,10,11,10,10)


def test_original_tests_and_port_sources_match_published_manifest():
    root=pathlib.Path(__file__).resolve().parents[1]
    manifest=json.loads((root/'docs/donor-research-20261213/provenance.json').read_text(encoding='utf-8'))
    originals=0
    for record in manifest['files']:
        raw=(root/record['path']).read_bytes()
        assert hashlib.sha256(raw).hexdigest()==record['target_sha256'],record['path']
        if record['exact_original_test']:
            assert record['source_sha256']==record['target_sha256'],record['path']
            originals+=1
    assert originals==15


def test_research_package_has_no_donor_grid_or_service_imports():
    root=pathlib.Path(__file__).resolve().parents[1]/'python/math_research'
    assert root.is_dir()
    forbidden={'strattester','market_data','grid','aiohttp','psycopg','asyncpg','requests','unified_system'}
    for path in root.rglob('*.py'):
        for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
            names=[a.name for a in node.names] if isinstance(node,ast.Import) else [node.module] if isinstance(node,ast.ImportFrom) and node.level==0 else []
            assert all(name.split('.')[0] not in forbidden for name in names),path
