"""Archived transport retains the exact reviewed Grid source identity."""
import importlib.util
import json
from pathlib import Path
import re
import unittest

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
        self.assertIn('e1ea525273aa2181e7357ca84a774ac2fb30ced0',seen)

    def test_enclosing_source_origin_is_the_actual_monorepo(self):
        for relative in ('integration/four_owner/cohort.json',
                         'docs/qualification/offline-causal-20261120/cohort.json'):
            cohort=json.loads((ROOT/relative).read_text(encoding='utf8'))
            self.assertEqual(cohort['sources']['unified_system']['repository'],'YehorBabenko88/trade')
            self.assertEqual(cohort['sources']['unified_system']['commit'],'ENCLOSING_HEAD')
            self.assertFalse(cohort['execution_authority'])
            self.assertFalse(cohort['trading_authorized'])
