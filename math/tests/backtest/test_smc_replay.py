import json
from math_backtest import rule_replay
from math_backtest.research import smc_replay as smc

M=smc.MINUTE

def bar(i,o,h,l,c,d=None):
    return smc.Bar(i*M,(i+1)*M,o,h,l,c,d)


def test_rollup_requires_every_minute_and_pins_close_in_utc():
    roll=smc.Rollup('3m')
    data=[100,102,99,101,0,2]
    assert roll.push(0,data,False) is None
    assert roll.push(2*M,data,True) is None
    assert roll.push(3*M,data,False) is None
    assert roll.push(4*M,data[:5]+[None],False) is None
    closed=roll.push(5*M,data,False)
    assert (closed.open_ms,closed.close_ms,closed.delta)==(3*M,6*M,None)


def test_break_creates_order_block_only_after_confirmed_swing_and_displacement():
    state=smc.Structure(smc.normalize({'pivot':1}))
    for i in range(10):
        state.push(bar(i,100,101,99,100))
    state.push(bar(10,100,103,99,101))
    assert state.high is None
    state.push(bar(11,101,102,99,100))
    assert state.high.price==103
    atr,shift,sweep,zone,fvg=state.push(bar(12,101,108,100,107))
    assert shift==(1,'BOS',103) and not sweep
    assert zone.origin==11*M and zone.known==13*M
    assert zone.side==1 and zone.touched(bar(13,107,108,101,104))


def test_retest_needs_aligned_frames_and_never_uses_creation_bar():
    engine=smc.Replay(smc.normalize({'delta':True}))
    for frame in engine.frames:engine.states[frame].bias=1
    higher=engine.states[engine.frames[0]]
    higher.high=smc.Swing(110,0)
    engine.setup=smc.Zone(1,99,101,10*M,7*M),98,'BOS',True
    assert engine.entry(bar(9,99,102,99,102,5),1,None,None,None,None) is None
    assert engine.setup
    assert engine.entry(bar(10,99,102,99,102,None),1,None,None,None,None) is None
    assert engine.counts['delta_missing']==1 and engine.setup is None
    engine.setup=smc.Zone(1,99,101,11*M,7*M),98,'BOS',True
    signal=engine.entry(bar(11,99,102,99,102,5),1,None,None,None,None)
    assert signal.side==1 and signal.stop==98 and signal.targets==(110,)


def test_smc_uses_shared_execution_and_rejects_too_close_target(monkeypatch):
    rr=rule_replay
    cfg,fields=rr.normalize(json.dumps({'kind':'smc','smc':{'entry':'1m','confirm':'3m','context':'5m'}}))
    monkeypatch.setattr(smc.Replay,'push',lambda self,ts,data,gap: smc.Signal(1,'signal',99,(100.4,103)) if ts==0 else None)
    legs=[]
    result=rr.run([(0,[100,101,99,100,0,None]),(M,[100,104,99.5,103,0,None])],cfg,fields,legs.append)
    assert result['trades']==1 and legs[0]['entry_ms']==M and legs[0]['exit_price']==103
    assert legs[0]['net_pct']>=1 and legs[0]['exit_reason']=='TP'
    monkeypatch.setattr(smc.Replay,'push',lambda self,ts,data,gap: smc.Signal(1,'signal',99,(100.4,)) if ts==0 else None)
    result=rr.run([(0,[100,101,99,100,0,None]),(M,[100,104,99.5,103,0,None])],cfg,fields,lambda _:None)
    assert result['trades']==0 and result['skipped']=={'NO_ELIGIBLE_LIQUIDITY_TARGET':1}
