"""Math P: T's rollback witnesses and strict bound authority responses."""
import sqlite3
import pytest
from math_backtest.persistence.result_store import ResultStore


IDENTITY={'request_sha256':'a'*64,'history_sha256':'b'*64,'variant_id':'v1','result_sha256':'c'*64}


def stage(store, name, token=7):
    store.stage(name,'run','BTCUSDT','A','1',{'value':1},created_at=10,
                job_id='job',lease_token=token,node_generation=3,scientific_identity=IDENTITY)


def verify(row):
    return row['job_id']=='job' and row['scientific_identity']==IDENTITY and row['metrics']=={'value':1}


def snapshot(store):
    return tuple(store.con.execute('SELECT * FROM '+table+' ORDER BY 1').fetchall()
                 for table in ('research_results','staged_research_results'))


def reopen(store):
    path=store.path
    store.close()
    result=ResultStore.open(path)
    assert result.integrity_check()
    return result


@pytest.mark.parametrize('existing',[False,True])
def test_stage_delete_failure_rolls_back_publication(tmp_path,existing):
    s=ResultStore.open(tmp_path/'db')
    if existing:
        stage(s,'first')
        assert s.promote('first',lambda:True,scientific_validator=verify)
    stage(s,'pending',8 if existing else 7)
    before=snapshot(s)
    s.con.execute("""CREATE TRIGGER abort_delete BEFORE DELETE ON staged_research_results
        BEGIN SELECT RAISE(ABORT,'injected stage deletion failure'); END""")
    with pytest.raises(sqlite3.IntegrityError,match='injected stage deletion failure'):
        s.promote('pending',lambda:True,scientific_validator=verify)
    s=reopen(s)
    assert snapshot(s)==before
    s.con.execute('DROP TRIGGER abort_delete')
    assert s.promote('pending',lambda:True,scientific_validator=verify)
    s=reopen(s)
    rows,stages=snapshot(s)
    assert len(rows)==1 and not stages
    assert rows[0][7]==(8 if existing else 7)
    s.close()


def test_validator_exception_preserves_staged_bytes(tmp_path):
    s=ResultStore.open(tmp_path/'db')
    stage(s,'pending')
    before=snapshot(s)
    def unavailable(row):
        raise RuntimeError('provider unavailable')
    with pytest.raises(RuntimeError,match='provider unavailable'):
        s.promote('pending',lambda:True,scientific_validator=unavailable)
    s=reopen(s)
    assert snapshot(s)==before
    assert s.recover_staged(lambda *a:a==('job',7,3),scientific_validator=verify)=={'promoted':1,'discarded':0}
    s.close()


@pytest.mark.parametrize('mode',['promote','recover'])
@pytest.mark.parametrize('kind',['lease','scientific'])
@pytest.mark.parametrize('response',[None,{'status':'DENIED'},1])
def test_malformed_authority_preserves_stage_for_retry(tmp_path,mode,kind,response):
    s=ResultStore.open(tmp_path/'db')
    stage(s,'pending')
    before=snapshot(s)
    lease=lambda *a: response if kind=='lease' else True
    scientific=lambda row: response if kind=='scientific' else verify(row)
    with pytest.raises(ValueError,match=kind+' validator must return an explicit bool'):
        if mode=='promote':
            s.promote('pending',lease,scientific_validator=scientific)
        else:
            s.recover_staged(lease,scientific_validator=scientific)
    s=reopen(s)
    assert snapshot(s)==before
    assert s.recover_staged(lambda *a:a==('job',7,3),scientific_validator=verify)=={'promoted':1,'discarded':0}
    s.close()


@pytest.mark.parametrize('kind',['lease','scientific'])
def test_explicit_denial_discards_stage_without_publication(tmp_path,kind):
    s=ResultStore.open(tmp_path/'db')
    stage(s,'pending')
    assert not s.promote('pending',lambda:kind!='lease',scientific_validator=lambda row:kind!='scientific')
    assert snapshot(s)==([],[])
    s.close()
