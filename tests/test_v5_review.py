import copy, unittest, hashlib
from unified_system.release_manifest import canonical, parse_manifest, validate_manifest
from unified_system.module_catalog import MODULE_IDS
REPOS={'market_data':'YehorBabenko88/bybit-cluster-grid','math':'YehorBabenko88/math','terminan':'YehorBabenko88/Terminan','unified_system':'YehorBabenko88/unified-system'}
def fixture():
    modules={}
    for name in MODULE_IDS:
        fmt='zipapp' if name=='terminan' else 'wheel'
        suffix='.pyz' if fmt=='zipapp' else '.whl'
        modules[name]=dict(version='1.0.0',commit='a'*40,tree='b'*40,api_major=1,dependencies={},artifact=dict(path='modules/'+name+suffix,sha256='c'*64,bytes=100,format=fmt,source_manifest_sha256='e'*64,runtime_lock_sha256='f'*64),provenance=dict(repository=REPOS[name],run_id='123',attempt=1,workflow_sha='a'*40))
    return dict(schema='unified.release.v5',release_id='review-1',sequence=1,publisher_sha256='d'*64,modules=modules,execution_authority=False,trading_authorized=False)
class Review(unittest.TestCase):
    def test_v5_roundtrip(self):
        m=fixture();self.assertEqual(parse_manifest(canonical(m),expected_publisher='d'*64),m)
    def test_negative_vectors(self):
        changes=[lambda m:m['modules'].pop('math'),lambda m:m['modules'].update(strattester=m['modules']['math']),lambda m:m['modules']['market_data']['provenance'].update(repository='YehorBabenko88/strattester'),lambda m:m['modules']['terminan']['artifact'].update(format='wheel'),lambda m:m['modules']['math']['artifact'].update(bytes=True),lambda m:m['modules']['math']['artifact'].update(path='../math.whl'),lambda m:m['modules']['math']['artifact'].pop('runtime_lock_sha256'),lambda m:m['modules']['math']['artifact'].update(source_manifest_sha256='bad'),lambda m:m.update(execution_authority=True),lambda m:m['modules']['math'].update(dependencies={'terminan':'2.0.0'})]
        for change in changes:
            with self.subTest(change=changes.index(change)):
                m=fixture();change(m)
                with self.assertRaises(ValueError):parse_manifest(canonical(m),expected_publisher='d'*64)
    def test_legacy_unchanged(self):
        m=fixture();m['schema']='unified.release.v4'
        for n,x in m['modules'].items():
            x['artifact']=dict(path='modules/'+n+'.zip',sha256='c'*64,bytes=100)
        self.assertEqual(parse_manifest(canonical(m),expected_publisher='d'*64),m)
    def test_canonical_and_publisher(self):
        m=fixture()
        for raw in (canonical(m)+b' ',canonical(m).replace(b'{',b'{"sequence":2,',1)):
            with self.assertRaises(ValueError):parse_manifest(raw,expected_publisher='d'*64)
        with self.assertRaises(ValueError):parse_manifest(canonical(m),expected_publisher='a'*64)
