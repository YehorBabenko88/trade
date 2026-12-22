"""Independent Math I checkpoint acceptance; run on exact PRE/POST installed wheels."""
import hashlib,json
import pytest
from math_backtest.research.organism_controller import ScientificOrganismController
from math_backtest.research.organism_checkpoint import save_checkpoint,load_checkpoint,export_state
from math_backtest.research.timescale_memory import MultiTimescaleMemory

def test_i_cp02_memory_policy(tmp_path):
    a=ScientificOrganismController(timescale_memory=MultiTimescaleMemory(short_decay=.1))
    b=ScientificOrganismController(timescale_memory=MultiTimescaleMemory(short_decay=.9))
    for v in (0.,1.,0.,1.): a.timescale_memory.add("c",v,"R")
    p=tmp_path/"state.json";save_checkpoint(a,p);before=export_state(b)
    try: load_checkpoint(b,p)
    except ValueError:
        assert export_state(b)==before;return
    assert a.timescale_memory.state("c","R")==b.timescale_memory.state("c","R")

def test_i_cp03_nonfinite_regime(tmp_path):
    a=ScientificOrganismController();b=ScientificOrganismController()
    a.timescale_memory.add("c",1.,"R")
    p=tmp_path/"state.json";save_checkpoint(a,p);before=export_state(b)
    e=json.loads(p.read_text());e["payload"]["learning"]["regime_memory"][0][2]=[float("nan")]
    e["sha256"]=hashlib.sha256(json.dumps(e["payload"],sort_keys=True,separators=(",",":"),ensure_ascii=True).encode()).hexdigest()
    p.write_text(json.dumps(e))
    with pytest.raises(ValueError):load_checkpoint(b,p)
    assert export_state(b)==before

def test_i_cp04_stale_channel(tmp_path):
    a=ScientificOrganismController();b=ScientificOrganismController()
    b.brain._channel("stale")
    p=tmp_path/"state.json";save_checkpoint(a,p);load_checkpoint(b,p)
    assert export_state(a)==export_state(b)
