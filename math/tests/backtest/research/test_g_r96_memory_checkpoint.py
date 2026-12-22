"""G r96 checkpoint successor; installed PRE/POST and native CI required."""
import copy
import hashlib
import json
import math
import os
import stat

import pytest
from math_backtest.research.organism_controller import ScientificOrganismController
from math_backtest.research.organism_checkpoint import export_state, save_checkpoint, load_checkpoint
from math_backtest.research.timescale_memory import MultiTimescaleMemory

def rewrite(p, payload):
    raw=json.dumps(payload,sort_keys=True,separators=(",",":"),ensure_ascii=True)
    p.write_text(json.dumps({"payload":payload,"sha256":hashlib.sha256(raw.encode()).hexdigest()}))

@pytest.mark.parametrize("bad",[float("nan"),float("inf"),float("-inf")])
def test_bad_add_and_corrupt_state_refused_without_mutation(bad):
    m=MultiTimescaleMemory()
    with pytest.raises(ValueError):m.add("new",bad,"R")
    assert not m._short and not m._regime and not m._long
    for _ in range(16):m.add("c",1.,"R")
    m._regime["c","R"].append(bad)
    before=repr((m._short,m._regime,m._long))
    with pytest.raises(ValueError):m.reactive_modifier("c","R")
    with pytest.raises(ValueError):m.consolidation_candidate("c","R")
    assert repr((m._short,m._regime,m._long))==before

def test_copy_factory_does_not_alias_original_policy():
    src=MultiTimescaleMemory(); dst=copy.deepcopy(src)
    dst.windows=(2,3,4)
    for _ in range(5):dst.add("c",1.,"R")
    assert [dst._short["c"].maxlen,dst._regime["c","R"].maxlen,dst._long["c"].maxlen]==[2,3,4]
    assert not src._short and not src._regime and not src._long

@pytest.mark.parametrize("mutate",[
    lambda p:p["timescale_memory_policy"]["windows"].__setitem__(0,True),
    lambda p:p["timescale_memory_policy"]["decays"].__setitem__(0,0),
    lambda p:p["learning"]["regime_memory"].append(["c","R",[1.]]),
    lambda p:p["learning"]["regime_memory"][0].__setitem__(0,1),
    lambda p:p["learning"]["short_memory"].__setitem__("c",[1.]*9),
])
def test_malformed_policy_and_rows(tmp_path,mutate):
    a=ScientificOrganismController();a.timescale_memory.add("c",1.,"R")
    b=ScientificOrganismController();before=export_state(b)
    p=tmp_path/"brain.json";payload=export_state(a);mutate(payload);rewrite(p,payload)
    raw=p.read_bytes()
    with pytest.raises(ValueError):load_checkpoint(b,p)
    assert export_state(b)==before and p.read_bytes()==raw

def test_same_policy_exact_replay_and_mode(tmp_path):
    kwargs=dict(short_window=2,regime_window=3,long_window=4,short_decay=.2)
    a=ScientificOrganismController(timescale_memory=MultiTimescaleMemory(**kwargs))
    b=ScientificOrganismController(timescale_memory=MultiTimescaleMemory(**kwargs))
    b.brain._channel("stale");b.homeostasis._h("stale")
    for x in (0.,1.,-1.,2.,3.):a.timescale_memory.add("c",x,"R")
    p=tmp_path/"brain.json";digest=save_checkpoint(a,p)
    if os.name=="posix":assert stat.S_IMODE(p.stat().st_mode)==0o600
    assert load_checkpoint(b,p)==digest
    assert export_state(a)==export_state(b)
    for x in (a,b):x.timescale_memory.add("new",1.,"R")
    assert export_state(a)==export_state(b)

def test_v5_unbound_policy_refusal(tmp_path):
    a=ScientificOrganismController();p=tmp_path/"brain.json"
    payload=export_state(a);payload["schema_version"]=5
    payload.pop("timescale_memory_policy");rewrite(p,payload)
    b=ScientificOrganismController();before=export_state(b);raw=p.read_bytes()
    with pytest.raises(ValueError,match="LEGACY_MEMORY_POLICY_UNBOUND"):load_checkpoint(b,p)
    assert export_state(b)==before and p.read_bytes()==raw

def test_corrupt_save_preserves_previous_bytes(tmp_path):
    a=ScientificOrganismController();p=tmp_path/"brain.json";save_checkpoint(a,p);raw=p.read_bytes()
    a.timescale_memory._regime["c","R"].append(float("nan"))
    with pytest.raises(ValueError):save_checkpoint(a,p)
    assert p.read_bytes()==raw and set(tmp_path.iterdir())=={p}
