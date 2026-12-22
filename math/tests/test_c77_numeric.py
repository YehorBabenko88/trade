"""Math C r77: typed observation identity and finite legacy financial math."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
import history_statistics as hs
import market_math as mm


def test_mixed_id_seeded_result_is_hash_independent():
    program = '''import json, history_statistics as hs
ids = [1, '1', 2, '2', 'z']
base = list(zip(ids, [0.] * 5))
variant = list(zip(ids, [-100., 100., -4., 4., 1.]))
print(json.dumps(hs.paired_observation_bootstrap(base, variant, runs=1, seed=17), sort_keys=True))'''
    results = []
    for seed in (0, 8, 11, 15):
        env = dict(os.environ, PYTHONHASHSEED=str(seed),
                   PYTHONPATH=str(Path(hs.__file__).resolve().parent))
        results.append(json.loads(subprocess.check_output([sys.executable, '-B', '-c', program], env=env, text=True, timeout=10)))
    assert all(result == results[0] for result in results)
    assert results[0]['paired'] == 5
    assert results[0]['ci95'] == [-1.4, -1.4]


@pytest.mark.parametrize('bad', [True, 1.0, ('1',)])
def test_unsupported_identifier_refused(bad):
    with pytest.raises(ValueError, match='identifier type'):
        hs.paired_observation_bootstrap([(bad, 0.)], [(bad, 1.)], runs=1)


def test_typed_distinct_large_id_and_null_skip():
    ids = [9007199254740993, '9007199254740993', '01', 1, None]
    result = hs.paired_observation_bootstrap(zip(ids, [0.] * 5), zip(ids, [1.] * 5), runs=5)
    assert result['paired'] == 4
    assert result['ci95'] == [1., 1.]
    with pytest.raises(ValueError, match='duplicate'):
        hs.paired_observation_bootstrap([(1, 0.), (1, 1.)], [], runs=1)


def test_sizing_cap_cannot_mask_overflow():
    with pytest.raises(ValueError):
        mm.paper_size_multiplier(1e308, 2., 1, 4.)


def test_valid_sizing_still_caps():
    assert mm.paper_size_multiplier(1., 2., 3, 4.) == 4.
    assert mm.paper_size_multiplier(1., 2., 1, 4.) == 2.


@pytest.mark.parametrize('call,args', [
    (mm.paper_scale_value, (1e308, 2.)),
    (mm.paper_net_pnl, (1e308, -1e308, 0.)),
    (mm.paper_equity_update, (1e308, 1e308, 0., 0., 1e308)),
    (mm.paper_equity_update, (-1e308, 1e308, -1e308, 0., 0.)),
])
def test_existing_financial_output_guards(call, args):
    with pytest.raises(ValueError):
        call(*args)


def test_bootstrap_existing_finite_output_guards():
    result = hs.block_observation_bootstrap([1e308, 1e308], block_size=2, runs=2)
    assert result['ci95'] == [1e308, 1e308]
    with pytest.raises(ValueError, match='finite'):
        hs.paired_observation_bootstrap([(1, -1e308), (2, 0.)], [(1, 1e308), (2, 0.)], runs=1)
