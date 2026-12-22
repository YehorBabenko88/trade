import json
import unittest
from unified_system import installer
from unified_system.release_manifest import canonical, parse_manifest

PUBLISHER='d'*64
REPOS={'market_data':'YehorBabenko88/bybit-cluster-grid','math':'YehorBabenko88/math','terminan':'YehorBabenko88/Terminan','unified_system':'YehorBabenko88/unified-system'}

def fixture():
    modules={}
    locked=[]
    for i,(name,repo) in enumerate(REPOS.items()):
        fmt='zipapp' if name=='terminan' else 'wheel'
        digest=str(i+1)*64
        modules[name]=dict(version='1.0.0',commit='a'*40,tree='b'*40,api_major=1,dependencies={},artifact=dict(path='modules/'+name+('.pyz' if fmt=='zipapp' else '.whl'),sha256=digest,bytes=100,format=fmt,source_manifest_sha256='e'*64,runtime_lock_sha256='f'*64),provenance=dict(repository=repo,run_id='123',attempt=1,workflow_sha='a'*40))
        locked.append(dict(descriptor=dict(module_id=name,api_major=1,api_minor=0,source_sha='a'*64,capabilities=[]),artifact_sha256=digest))
    return dict(schema='unified.release.v5',release_id='review',sequence=1,publisher_sha256=PUBLISHER,modules=modules,execution_authority=False,trading_authorized=False),dict(lock_version=2,modules=locked)

class MetadataBinding(unittest.TestCase):
    def check(self,m,l):
        return installer.validate_v5_metadata(canonical(m),json.dumps(l).encode(),expected_publisher=PUBLISHER)
    def test_exact_cohort(self):
        m,l=fixture(); result=self.check(m,l)
        self.assertEqual(result['mode'],'METADATA_ONLY')
        self.assertFalse(result['physical_deployment_allowed'])
        self.assertFalse(result['execution_authority'])
    def test_v4_downgrade(self):
        m,l=fixture();m['schema']='unified.release.v4'
        for n,x in m['modules'].items():x['artifact']=dict(path='modules/'+n+'.zip',sha256=x['artifact']['sha256'],bytes=100)
        self.assertEqual(parse_manifest(canonical(m),expected_publisher=PUBLISHER),m)
        with self.assertRaises(ValueError):self.check(m,l)
    def test_partial_lock(self):
        m,l=fixture();l['modules'].pop()
        with self.assertRaises(ValueError):self.check(m,l)
    def test_cross_owner_digest_swap(self):
        m,l=fixture();a,b=l['modules'][:2];a['artifact_sha256'],b['artifact_sha256']=b['artifact_sha256'],a['artifact_sha256']
        with self.assertRaises(ValueError):self.check(m,l)
    def test_donor_provenance(self):
        m,l=fixture();m['modules']['market_data']['provenance']['repository']='YehorBabenko88/strattester'
        with self.assertRaises(ValueError):self.check(m,l)
    def test_duplicate_lock_key(self):
        m,l=fixture();raw=json.dumps(l).replace('"lock_version": 2','"lock_version": 3, "lock_version": 2')
        with self.assertRaises(ValueError):installer.validate_v5_metadata(canonical(m),raw.encode(),expected_publisher=PUBLISHER)
    def test_legacy_partial_plan_unchanged(self):
        _,l=fixture();l['modules']=l['modules'][:1]
        self.assertEqual(installer.plan(l)['would_install'],['market_data'])
