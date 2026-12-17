"""Runtime gate source-proof parsing: malformed proofs get a typed, fail-closed refusal.

Pure: runs runtime_gate.main against temporary files only; never starts code.
Valid and unqualified proofs keep their pre-existing outcomes.
"""
import contextlib,io,json,pathlib,sys,tempfile,unittest
ROOT=pathlib.Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:sys.path.insert(0,str(ROOT))
from integration.four_owner import runtime_gate as gate

PREFIX={'browser':'BROWSER_UNQUALIFIED','managed-runtime':'TERMINAN_RUNTIME_UNQUALIFIED','pipeline':'PIPELINE_UNQUALIFIED'}
VALID={'qualification':'PASS_SCOPED','release_status':'NO_GO','execution_authority':False,'trading_authorized':False}
CASES=(
 ('valid',json.dumps(VALID).encode(),'CANONICAL_STARTUP_ADMISSION_REQUIRED'),
 ('missing_authority',json.dumps({k:v for k,v in VALID.items() if k!='execution_authority'}).encode(),'SOURCE_RUN_UNQUALIFIED'),
 ('true_authority',json.dumps(dict(VALID,execution_authority=True)).encode(),'SOURCE_RUN_UNQUALIFIED'),
 ('array',b'[]','MALFORMED_SOURCE_PROOF'),
 ('null',b'null','MALFORMED_SOURCE_PROOF'),
 ('truncated',b'{"x":','MALFORMED_SOURCE_PROOF'),
 ('duplicate_key',b'{"qualification":"FAIL","qualification":"PASS_SCOPED","release_status":"NO_GO","execution_authority":false,"trading_authorized":false}','MALFORMED_SOURCE_PROOF'),
 ('nonfinite',b'{"x":NaN}','MALFORMED_SOURCE_PROOF'),
)

class RuntimeGateSourceProofTests(unittest.TestCase):
 def run_gate(self,kind,payload):
  with tempfile.TemporaryDirectory() as tmp:
   tmp=pathlib.Path(tmp);source=tmp/'proof.json';source.write_bytes(payload);out=tmp/'evidence'
   err=io.StringIO()
   with contextlib.redirect_stderr(err):rc=gate.main(['--source-proof',str(source),'--output',str(out)],kind=kind)
   return rc,json.loads((out/'evidence.json').read_text(encoding='utf8')),err.getvalue().strip().splitlines()[-1]

 def test_every_kind_and_case_is_blocked_with_typed_reason(self):
  for kind in PREFIX:
   for name,payload,reason in CASES:
    with self.subTest(kind=kind,case=name):
     rc,report,line=self.run_gate(kind,payload)
     self.assertEqual(rc,1)
     self.assertEqual((report['status'],report['passed'],report['release_status']),('BLOCKED',False,'NO_GO'))
     self.assertIs(report['execution_authority'],False);self.assertIs(report['trading_authorized'],False)
     self.assertEqual(report['native_installation'],'NOT_RUN')
     self.assertEqual(line,PREFIX[kind]+':'+reason)
     if reason=='MALFORMED_SOURCE_PROOF':
      self.assertEqual(report['missing_proofs'][0],'MALFORMED_SOURCE_PROOF')
      self.assertEqual(report['source_qualification'],'NOT_RUN')
     elif reason=='SOURCE_RUN_UNQUALIFIED':
      self.assertEqual(report['missing_proofs'][0],'SOURCE_RUN_UNQUALIFIED')
     else:
      self.assertNotIn('SOURCE_RUN_UNQUALIFIED',report['missing_proofs'])
      self.assertNotIn('MALFORMED_SOURCE_PROOF',report['missing_proofs'])

if __name__=='__main__':unittest.main()
