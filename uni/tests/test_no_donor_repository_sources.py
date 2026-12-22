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


class NoDonorRepositorySources(unittest.TestCase):
    def test_workflows_do_not_check_out_donor_repositories(self):
        offenders=[]
        for path in sorted((ROOT.parent/'.github'/'workflows').glob('uni-*.y*ml')):
            for line in path.read_text(encoding='utf-8').splitlines():
                m=re.match(r'\s*repository:\s*([^\s#]+)',line)
                if m and m.group(1).strip('\'"') in DONORS:offenders.append(path.name)
        # D8 resolved: no exception list; zero donor checkouts in every workflow.
        self.assertEqual(sorted(set(offenders)),[])

    def test_four_owner_cohort_sources_are_receivers_only(self):
        cohort=json.loads((ROOT/'integration'/'four_owner'/'cohort.json').read_text(encoding='utf-8'))
        repos={name:spec.get('repository') for name,spec in cohort['sources'].items()}
        self.assertFalse(set(repos.values())&set(DONORS),repos)
        self.assertEqual(repos.get('market_data'),'YehorBabenko88/bybit-cluster-grid')

    def test_paper_causal_cohort_sources_are_receivers_only(self):
        # The live paper-causal cohort (scripts/ci_paper_causal.py) enforces repository origins.
        cohort=json.loads((ROOT/'docs'/'qualification'/'offline-causal-20261120'/'cohort.json').read_text(encoding='utf-8'))
        repos={name:spec.get('repository') for name,spec in cohort['sources'].items()}
        self.assertFalse(set(repos.values())&set(DONORS),repos)
        self.assertEqual(repos.get('market_data'),'YehorBabenko88/bybit-cluster-grid')

    def test_current_coordination_baselines_name_no_donor_repository(self):
        # D9: coordination/*.json current baselines list the four receivers; retired donor ids
        # may appear only as bare ids. repository-audit.json is a dated GitHub metadata snapshot.
        pattern=re.compile(r'YehorBabenko88/(strattester|meta_analyse)\b')
        offenders=[p.name for p in sorted((ROOT/'coordination').glob('*.json'))
                   if p.name!='repository-audit.json' and pattern.search(p.read_text(encoding='utf-8'))]
        self.assertEqual(offenders,[])
        manifest=json.loads((ROOT/'coordination'/'integration-manifest.v1.json').read_text(encoding='utf-8'))
        self.assertEqual(set(manifest['modules']),{'unified-system','bybit-cluster-grid','math','Terminan'})
        self.assertGreaterEqual(manifest['revision'],4)


if __name__=='__main__':
    unittest.main()
