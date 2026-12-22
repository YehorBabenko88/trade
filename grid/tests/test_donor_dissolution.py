"""Donor (strattester/meta_analyse) dissolution acceptance for Grid.

Proves the data-first child entry and release recognition no longer need donor sources.
"""
import ast,io,json,pathlib,subprocess,sys

import pytest

ROOT=pathlib.Path(__file__).resolve().parents[1]
WORKER=ROOT/'grid'/'data_first_worker.py'


def _imports(path):
    tree=ast.parse(path.read_text(encoding='utf-8'))
    out=set()
    for node in ast.walk(tree):
        if isinstance(node,ast.Import):out.update(a.name.split('.')[0] for a in node.names)
        elif isinstance(node,ast.ImportFrom) and node.module:out.add(node.module.split('.')[0])
    return out


def test_runtime_paths_import_no_donor_package():
    for rel in ('grid/data_first_worker.py','grid/data_first_process.py','grid/data_first_runtime.py','grid/update_manager.py'):
        assert not _imports(ROOT/rel)&{'strattester','meta_analyse'},rel


def test_worker_relative_path_is_grid_owned():
    from grid.data_first_process import WORKER_RELATIVE
    assert WORKER_RELATIVE=='grid/data_first_worker.py' and (ROOT/WORKER_RELATIVE).is_file()


def _init(nonce='a'*64,job=None):
    from grid.data_first_worker import frame
    return frame(nonce,0,'INIT',{'job':job if job is not None else {'id':'j','lease_owner':'n','lease_generation':1,'payload':{}}})


def test_worker_main_preserves_donor_not_implemented_contract():
    # Same isolated flags as the protected bootstrap; the donor main always refused provisioning.
    proc=subprocess.run([sys.executable,'-I','-S','-B',str(WORKER)],input=_init(),capture_output=True,timeout=30)
    assert proc.returncode==78
    reply=json.loads(proc.stdout)
    assert reply['op']=='ERROR' and reply['body']=={'code':'PROCESS_PROVISIONING_NOT_IMPLEMENTED'} and reply['seq']==1


def test_worker_main_refuses_without_isolated_flags():
    proc=subprocess.run([sys.executable,str(WORKER)],input=_init(),capture_output=True,timeout=30)
    assert proc.returncode==78 and proc.stdout==b''


def test_serve_requires_owner_executor_and_runs_checkpoint_protocol():
    import grid.data_first_worker as w
    nonce='b'*64;job={'id':'j','lease_owner':'n','lease_generation':1,'payload':{'x':1}}
    calls=[]
    class Executor:
        def validate_assigned(self,job_,expected_source):calls.append(('validate',expected_source))
        def execute_assigned(self,job_,lease,expected_source):
            calls.append(('execute',expected_source));lease.publish(job_,1,'COMPLETED',{'ok':True})
    body={'sequence':1,'state':'COMPLETED','checkpoint':{'ok':True}}
    ack={'accepted':True,'sha256':w.digest(body),'state':'COMPLETED','request_sha256':w.digest(job['payload'])}
    stdin=io.BytesIO(w.frame(nonce,0,'INIT',{'job':job})+w.frame(nonce,1,'ACK',{'op':'CHECKPOINT','value':ack}))
    stdout=io.BytesIO()
    assert w.serve(Executor(),'c'*40,input_stream=stdin,output_stream=stdout)==0
    frames=[json.loads(l) for l in stdout.getvalue().splitlines()]
    assert [f['op'] for f in frames]==['CHECKPOINT','DONE'] and calls==[('validate','c'*40),('execute','c'*40)]
    # No executor (e.g. donor scheduler absent) is refused before any effect.
    stdout=io.BytesIO()
    assert w.serve(None,'c'*40,input_stream=io.BytesIO(w.frame(nonce,0,'INIT',{'job':job})),output_stream=stdout)==78
    assert json.loads(stdout.getvalue())['body']=={'code':'PROCESS_ADMISSION_REQUIRED'}


def _release(tmp_path,name,modules,manifest=True,extra=()):
    d=tmp_path/name;d.mkdir()
    if manifest:(d/'unified-release.json').write_text('{}',encoding='utf-8')
    for m in modules:(d/'modules'/m).mkdir(parents=True)
    for e in extra:
        p=d/e;p.parent.mkdir(parents=True,exist_ok=True);p.write_text('',encoding='utf-8')
    return d


@pytest.mark.parametrize('name,modules,expected',[
    ('four_receiving',('unified-system','grid','math','terminan'),True),
    ('historical_six',('unified-system','grid','strattester','math','meta_analyse','terminan'),True),
    ('missing_math',('unified-system','grid','terminan'),False),
    ('donors_only',('strattester','meta_analyse'),False),
])
def test_release_runnable_accepts_donor_free_four_module_release(tmp_path,name,modules,expected):
    from grid.update_manager import _release_runnable
    assert _release_runnable(_release(tmp_path,name,modules)) is expected


def test_release_runnable_requires_manifest_for_module_layout(tmp_path):
    from grid.update_manager import _release_runnable
    assert _release_runnable(_release(tmp_path,'no_manifest',('unified-system','grid','math','terminan'),manifest=False)) is False
