"""Archived transport retains the exact reviewed Grid source identity."""
import importlib.util
import json
from pathlib import Path
import re
import os
import sys
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('grid_archive_qualification',ROOT/'scripts/qualify_four_owner.py')
qualification=importlib.util.module_from_spec(spec)
spec.loader.exec_module(qualification)


class ArchiveFence:
    def __init__(self,origin,head,tree):
        self.values={('remote','get-url','origin'):origin,('rev-parse','HEAD'):head,
                     ('rev-parse','HEAD^{tree}'):tree}

    def git(self,*args):
        return (self.values[args]+'\n').encode()


class GridArchiveSourceTests(unittest.TestCase):
    def test_archive_origin_requires_reviewed_commit_tree_and_owner(self):
        archive='https://github.com/YehorBabenko88/r41-custody-archive.git'
        for owner,pins in qualification.OWNER_ARCHIVE_TREES.items():
            wrong_owner=next(name for name in qualification.OWNER_ARCHIVE_TREES if name!=owner)
            for head,tree in pins.items():
                self.assertEqual(qualification.require_source_origin(ArchiveFence(archive,head,tree),owner),archive)
                for origin,h,t,repo in ((archive,head,'0'*40,owner),(archive,'0'*40,tree,owner),
                                        (archive,head,tree,wrong_owner),
                                        (archive+'.attacker.invalid',head,tree,owner)):
                    with self.assertRaises(ValueError):
                        qualification.require_source_origin(ArchiveFence(origin,h,t),repo)

    def test_archive_checkouts_keep_explicit_commit_and_tree_guards(self):
        seen=set()
        pins={head:tree for entries in qualification.OWNER_ARCHIVE_TREES.values() for head,tree in entries.items()}
        for path in (ROOT.parent/'.github/workflows').glob('*.yml'):
            blocks=re.split(r'(?=^      - )',path.read_text(encoding='utf8'),flags=re.M)
            for at,block in enumerate(blocks):
                if 'repository: YehorBabenko88/r41-custody-archive' not in block:
                    continue
                head=re.search(r'^          ref: ([0-9a-f]{40})$',block,re.M).group(1)
                guard=blocks[at+1]
                self.assertIn('rev-parse HEAD)',guard)
                self.assertIn('rev-parse HEAD^{tree})',guard)
                self.assertIn(head,guard)
                self.assertIn(pins[head],guard)
                seen.add(head)
        self.assertIn('a44ce268c39170dfd377b25c75aa3648fcf3476e',seen)

    def test_enclosing_source_origin_is_the_actual_monorepo(self):
        for relative in ('integration/four_owner/cohort.json',
                         'docs/qualification/offline-causal-20261120/cohort.json'):
            cohort=json.loads((ROOT/relative).read_text(encoding='utf8'))
            self.assertEqual(cohort['sources']['unified_system']['repository'],'YehorBabenko88/trade')
            self.assertEqual(cohort['sources']['unified_system']['commit'],'ENCLOSING_HEAD')
            self.assertFalse(cohort['execution_authority'])
            self.assertFalse(cohort['trading_authorized'])

    def test_four_owner_checkouts_match_their_declared_cohort(self):
        configs={'uni-paper-causal.yml':'docs/qualification/offline-causal-20261120/cohort.json'}
        for name in ('uni-owner-boundary.yml','uni-owner-source-suite.yml','uni-four-source-integration.yml'):
            configs[name]='integration/four_owner/cohort.json'
        for workflow,relative in configs.items():
            cohort=json.loads((ROOT/relative).read_text(encoding='utf8'))
            text=(ROOT.parent/'.github/workflows'/workflow).read_text(encoding='utf8')
            for block in re.split(r'(?=^      - )',text,flags=re.M):
                path=re.search(r'^          path: uni/\.source/(market_data|math|terminan)$',block,re.M)
                if path:
                    head=re.search(r'^          ref: ([0-9a-f]{40})$',block,re.M).group(1)
                    self.assertEqual(head,cohort['sources'][path.group(1)]['commit'],workflow)

    def test_early_source_refusal_is_not_reported_as_an_origin_change(self):
        if not (sys.flags.isolated and sys.dont_write_bytecode):
            code=("import sys,unittest; sys.path.insert(0,sys.argv[1]); "
                  "suite=unittest.defaultTestLoader.loadTestsFromName(sys.argv[2]); "
                  "result=unittest.TextTestRunner(verbosity=2).run(suite); "
                  "raise SystemExit(0 if result.testsRun==1 and result.wasSuccessful() and not result.skipped else 1)")
            case='tests.test_grid_archive_sources.GridArchiveSourceTests.test_early_source_refusal_is_not_reported_as_an_origin_change'
            child=subprocess.run([sys.executable,'-I','-S','-B','-c',code,str(ROOT),case],
                                 cwd=ROOT,capture_output=True,text=True,timeout=60,check=False)
            self.assertEqual(child.returncode,0,child.stdout+child.stderr)
            return
        class RefusedFence:
            before=None
            def __init__(self,*args,**kwargs):
                pass
            def check(self):
                raise ValueError('INITIAL_SOURCE_REFUSED')
        with tempfile.TemporaryDirectory() as tmp:
            base=Path(tmp).resolve()
            root=base/'root'
            root.mkdir()
            cohort=(ROOT/'docs/qualification/offline-causal-20261120/cohort.json').read_bytes()
            (root/'cohort.json').write_bytes(cohort)
            out=base/'evidence'
            paths=list(sys.path)
            cache=sys.pycache_prefix
            try:
                sys.path.insert(0,str(ROOT))
                with patch.object(qualification,'ROOT',root),patch.dict(os.environ,{'GITHUB_ACTIONS':'true','RUNNER_ENVIRONMENT':'github-hosted'}),patch('integration.source_guard.SourceFence',RefusedFence),patch.object(qualification,'require_source_origin',return_value='same-origin'):
                    with self.assertRaisesRegex(ValueError,'INITIAL_SOURCE_REFUSED'):
                        qualification.main(['--root-head','a'*40,'--market-data',str(base/'data'),
                            '--math',str(base/'math'),'--terminan',str(base/'term'),'--out',str(out)],cohort_file='cohort.json')
                report=json.loads((out/'evidence.json').read_bytes())
                self.assertNotIn('source_post_errors',report)
                self.assertEqual(report['qualification'],'FAIL')
            finally:
                sys.path[:]=paths
                sys.pycache_prefix=cache
