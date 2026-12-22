import pytest
from math_backtest.persistence.result_store import ResultStore


IDENTITY={'request_sha256':'a'*64,'history_sha256':'b'*64,'variant_id':'v1','result_sha256':'c'*64}


def stage(store, name, *, identity=IDENTITY, token=7, generation=3, value=1, at=10):
    store.stage(name,'run','BTCUSDT','A','1',{'value':value},created_at=at,
                job_id='job',lease_token=token,node_generation=generation,scientific_identity=identity)


def verify(row):
    return row['job_id']=='job' and row['symbol']=='BTCUSDT' and row['scientific_identity']==IDENTITY and row['metrics']=={'value':1}


def test_bound_publication_requires_exact_validator_and_survives_reopen(tmp_path):
    s=ResultStore.open(tmp_path/'db')
    stage(s,'first')
    with pytest.raises(ValueError,match='validator required'):
        s.promote('first',lambda:True)
    assert s.promote('first',lambda:True,scientific_validator=verify)
    s.close()
    s=ResultStore.open(tmp_path/'db')
    assert s.latest_fenced('BTCUSDT','A',lambda *a:True) is None
    row=s.latest_fenced('BTCUSDT','A',lambda *a:True,scientific_validator=verify)
    assert row['scientific_identity']==IDENTITY
    assert row['created_at']==10
    s.close()


@pytest.mark.parametrize('change',[{'variant_id':'v2'},{'history_sha256':'d'*64},
                                    {'request_sha256':'d'*64},{'result_sha256':'d'*64}])
def test_higher_token_cannot_change_original_binding(tmp_path,change):
    s=ResultStore.open(tmp_path/'db')
    stage(s,'first')
    assert s.promote('first',lambda:True,scientific_validator=verify)
    stage(s,'conflict',identity={**IDENTITY,**change},token=8,generation=4)
    assert not s.promote('conflict',lambda:True,scientific_validator=lambda row:True)
    assert s.latest_fenced('BTCUSDT','A',lambda *a:True,scientific_validator=verify)['lease_token']==7
    s.close()


def test_unbound_higher_token_cannot_replace_bound_result(tmp_path):
    s=ResultStore.open(tmp_path/'db')
    stage(s,'first')
    assert s.promote('first',lambda:True,scientific_validator=verify)
    stage(s,'unbound',identity=None,token=8,generation=4)
    assert not s.promote('unbound',lambda:True)
    s.close()


def test_stage_id_cannot_be_replaced_and_exact_replay_is_harmless(tmp_path):
    s=ResultStore.open(tmp_path/'db')
    s.stage('same','run','BTCUSDT','A','1',{'value':1},created_at=10,job_id='job',lease_token=7)
    s.stage('same','run','BTCUSDT','A','1',{'value':1},created_at=99,job_id='job',lease_token=7)
    with pytest.raises(ValueError,match='conflicting stage'):
        s.stage('same','run','BTCUSDT','A','1',{'value':2},job_id='other',lease_token=8)
    assert s.promote('same',lambda:True)
    assert s.latest('BTCUSDT','A')['created_at']==10
    s.close()


def test_recovery_revalidates_current_row_after_scan(tmp_path,monkeypatch):
    path=tmp_path/'db'; s=ResultStore.open(path)
    s.stage('same','run','BTCUSDT','A','1',{},job_id='old',lease_token=7,node_generation=3)
    original=s.promote
    def swap_then_promote(stage_id,*args,**kwargs):
        other=ResultStore.open(path)
        other.discard_stage(stage_id)
        other.stage(stage_id,'run','BTCUSDT','A','1',{},job_id='new',lease_token=8,node_generation=4)
        other.close()
        return original(stage_id,*args,**kwargs)
    monkeypatch.setattr(s,'promote',swap_then_promote)
    assert s.recover_staged(lambda job,token,generation:(job,token,generation)==('old',7,3))=={'promoted':0,'discarded':1}
    assert s.latest('BTCUSDT','A') is None
    s.close()


def test_bound_recovery_refuses_missing_validator_and_replays_same_identity(tmp_path):
    path=tmp_path/'db'; s=ResultStore.open(path)
    stage(s,'first'); s.close(); s=ResultStore.open(path)
    with pytest.raises(ValueError,match='validator required'):
        s.recover_staged(lambda *a:True)
    assert s.recover_staged(lambda *a:True,scientific_validator=verify)=={'promoted':1,'discarded':0}
    stage(s,'next',token=8,generation=4,at=99)
    assert s.promote('next',lambda:True,scientific_validator=verify)
    row=s.latest_fenced('BTCUSDT','A',lambda *a:True,scientific_validator=verify)
    assert (row['created_at'],row['lease_token'])==(10,8)
    s.close()


@pytest.mark.parametrize('identity',[{'variant_id':'v1'}, {**IDENTITY,'history_sha256':'bad'}])
def test_invalid_identity_is_rejected(tmp_path,identity):
    s=ResultStore.open(tmp_path/'db')
    with pytest.raises(ValueError):
        stage(s,'bad',identity=identity)
    assert s.con.execute('SELECT count(*) FROM staged_research_results').fetchone()==(0,)
    s.close()


def test_legacy_recovery_positive_control(tmp_path):
    path=tmp_path/'db'; s=ResultStore.open(path)
    s.stage('legacy','run','BTCUSDT','A','1',{'value':1},job_id='job',lease_token=7,node_generation=3)
    s.close();s=ResultStore.open(path)
    assert s.recover_staged(lambda *a:a==('job',7,3))=={'promoted':1,'discarded':0}
    assert s.latest_fenced('BTCUSDT','A',lambda *a:True)['metrics']=={'value':1}
    s.close()
