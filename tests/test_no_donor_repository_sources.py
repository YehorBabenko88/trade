"""Donor dissolution guard: CI and the four-owner cohort never fetch retired donor repositories.

Commits formerly fetched from YehorBabenko88/strattester exist with identical trees in
YehorBabenko88/bybit-cluster-grid (shared history, branch archive/strattester-repo-20261205),
so the receiving owner repository is the only allowed source.
"""
import json
import pathlib
import re
import unittest

ROOT=pathlib.Path(__file__).resolve().parents[1]
DONORS=('YehorBabenko88/strattester','YehorBabenko88/meta_analyse')


# Owner decision pending (UNI A): tests/ci/test_collector_qualification_source.py
# explicitly forbids bybit-cluster-grid in this workflow, so its data source is not
# switched here. It must be resolved before the donor repository is deleted.
PENDING_OWNER_DECISION=frozenset({'collector-offline-qualified.yml'})


class NoDonorRepositorySources(unittest.TestCase):
    def test_workflows_do_not_check_out_donor_repositories(self):
        offenders=[]
        for path in sorted((ROOT/'.github'/'workflows').glob('*.y*ml')):
            for line in path.read_text(encoding='utf-8').splitlines():
                m=re.match(r'\s*repository:\s*([^\s#]+)',line)
                if m and m.group(1).strip('\'"') in DONORS:offenders.append(path.name)
        self.assertEqual(sorted(set(offenders)-PENDING_OWNER_DECISION),[])
        self.assertEqual(sorted(set(offenders)&PENDING_OWNER_DECISION),sorted(PENDING_OWNER_DECISION),'pending entry resolved: remove it')

    def test_four_owner_cohort_sources_are_receivers_only(self):
        cohort=json.loads((ROOT/'integration'/'four_owner'/'cohort.json').read_text(encoding='utf-8'))
        repos={name:spec.get('repository') for name,spec in cohort['sources'].items()}
        self.assertFalse(set(repos.values())&set(DONORS),repos)
        self.assertEqual(repos.get('market_data'),'YehorBabenko88/bybit-cluster-grid')


if __name__=='__main__':
    unittest.main()
