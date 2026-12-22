"""Independent arithmetic and file-publication regressions for G96."""
from fractions import Fraction
import json
import math
from pathlib import Path

import pytest
from math_backtest.research import organism_checkpoint as checkpoint
from math_backtest.research.organism_controller import ScientificOrganismController
from math_backtest.research.structural_state_graph import StructuralStateGraph


@pytest.mark.parametrize('counts,prior', [((10**400, 1), 1.), ((10**308, 10**308), 1.),
    ((10**400, 2*10**400, 3*10**400), .125), ((2, 1), 1e308), ((2, 1), 1.)])
def test_exact_count_probability_oracle(counts, prior):
    g = StructuralStateGraph(prior_strength=prior)
    for i,n in enumerate(counts):
        g._edges['A',str(i)] = n
    f = g.forecast('A')
    p = Fraction(prior)
    den = sum(counts) + p*len(counts)
    expected = {str(i):float((n+p)/den) for i,n in enumerate(counts)}
    assert f.samples == sum(counts)
    for target, prob, count in f.ranked:
        assert count == counts[int(target)]
        assert math.isclose(prob,expected[target],rel_tol=1e-14,abs_tol=0.)
    assert math.isclose(sum(row[1] for row in f.ranked),1.)
    assert math.isfinite(f.entropy) and 0 <= f.confidence <= 1


def test_failed_publication_cleans_only_owned_temp(tmp_path, monkeypatch):
    path = tmp_path/'brain.json'
    org = ScientificOrganismController()
    checkpoint.save_checkpoint(org,path); before = path.read_bytes()
    foreign = path.with_suffix('.json.tmp'); foreign.write_bytes(b'other writer')
    def fail(src,dst):
        assert Path(src) != foreign
        raise OSError('injected rename refusal')
    monkeypatch.setattr(checkpoint.os,'replace',fail)
    org.brain.potential=.2
    with pytest.raises(OSError):checkpoint.save_checkpoint(org,path)
    assert path.read_bytes()==before
    assert foreign.read_bytes()==b'other writer'
    assert set(tmp_path.iterdir())=={path,foreign}


def test_successful_publication_preserves_unrelated_staging_file(tmp_path):
    path = tmp_path/'brain.json'
    foreign = path.with_suffix('.json.tmp');foreign.write_bytes(b'other writer')
    digest = checkpoint.save_checkpoint(ScientificOrganismController(),path)
    assert json.loads(path.read_text())['sha256']==digest
    assert foreign.read_bytes()==b'other writer'
    assert set(tmp_path.iterdir())=={path,foreign}
