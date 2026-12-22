"""Fixtures from actual historical save_checkpoint producers, not edited schemas."""
import hashlib
from pathlib import Path
import pytest
from math_backtest.research.organism_controller import ScientificOrganismController
from math_backtest.research import organism_checkpoint as cp

@pytest.mark.parametrize("version,sha,code",[
    (4,"55703c7db419c4f86e0cf03eca8ff3f3c01da73a0b4180e610880823ac569c47","LEGACY_GRAPH_POLICY_UNBOUND"),
    (5,"75feb929fc134c6706bd3e6fe469528ebfc79a8ed176ffb9c212ca511501d3a1","LEGACY_MEMORY_POLICY_UNBOUND"),
])
def test_original_producer_fixture_refused(tmp_path,version,sha,code):
    fixture=Path(__file__).with_name("fixtures")/f"checkpoint-genuine-v{version}.json"
    raw=fixture.read_bytes()
    assert hashlib.sha256(raw).hexdigest()==sha
    p=tmp_path/"checkpoint.json";p.write_bytes(raw)
    live=ScientificOrganismController();live.brain._channel("destination").conductance=1.7
    before=cp.export_state(live)
    with pytest.raises(cp.CheckpointRefusal) as exc:cp.load_checkpoint(live,p)
    assert exc.value.code==code
    assert cp.export_state(live)==before and p.read_bytes()==raw and fixture.read_bytes()==raw
