import json
import unittest
from unified_system.lockfile import validate_lock, parse_lock
from unified_system.installer import plan
from unified_system.contracts import ContractError
from unified_system.module_catalog import MODULE_IDS


def fixture(owners=('market_data',)):
    return {'lock_version':2,'modules':[{'descriptor':{'module_id':owner,'api_major':1,'api_minor':0,'source_sha':'a'*64,'capabilities':[]},'artifact_sha256':'b'*64} for owner in owners]}

class AdmissionTests(unittest.TestCase):
    def test_partial_legacy(self): self.assertEqual(validate_lock(fixture()), ('market_data',))
    def test_complete(self): self.assertEqual(validate_lock(fixture(MODULE_IDS),require_complete=True),tuple(sorted(MODULE_IDS)))
    def test_partial_refused(self):
        with self.assertRaises(ContractError): validate_lock(fixture(),require_complete=True)
    def test_empty_refused(self):
        with self.assertRaises(ContractError): validate_lock(fixture(()),require_complete=True)
    def test_nested_duplicate(self):
        raw=json.dumps(fixture()).replace('"api_major": 1','"api_major": 9, "api_major": 1')
        with self.assertRaises(ContractError): parse_lock(raw)
    def test_top_duplicate(self):
        with self.assertRaises(ContractError): parse_lock('{"lock_version":3,"lock_version":2,"modules":[]}')
    def test_parse_full(self): self.assertEqual(parse_lock(json.dumps(fixture(MODULE_IDS)),require_complete=True)['lock_version'],2)
    def test_parse_partial(self):
        with self.assertRaises(ContractError): parse_lock(json.dumps(fixture()),require_complete=True)
    def test_plan_full(self): self.assertFalse(plan(fixture(MODULE_IDS),require_complete=True)['mutations_performed'])
    def test_plan_partial(self):
        with self.assertRaises(ContractError): plan(fixture(),require_complete=True)
    def test_invalid_policy(self):
        with self.assertRaises(ContractError): validate_lock(fixture(),require_complete=1)
    def test_retired(self):
        for donor in ('strattester','meta_analyse'):
            with self.assertRaises(ContractError): validate_lock(fixture((donor,)))
    def test_deep_input(self):
        with self.assertRaises(ContractError): parse_lock('['*2000+']'*2000)
