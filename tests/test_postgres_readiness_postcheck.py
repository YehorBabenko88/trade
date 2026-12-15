"""Inert boundary regression: a readiness response is not a current grant."""
from pathlib import Path
from types import SimpleNamespace
import unittest

from unified_system import service_postgres as pg


class ReadinessPostcheckTests(unittest.TestCase):
    def fixture(self, failure):
        plan = dict(database='unified_lab_fixture', user='unified_lab_fixture',
                    cluster=str(Path.cwd().resolve()), port=55479)
        state = dict(granted=True, current=True, alive=True, stops=0)
        server = SimpleNamespace(alive=lambda: state['alive'])
        grant = SimpleNamespace(require_current=lambda: state['granted'])

        def ready(*args, **kwargs):
            proof = dict(version_num=180001, database=plan['database'],
                         user=plan['user'], data_directory=plan['cluster'],
                         port=plan['port'], system_identifier='123456789',
                         bootstrap_login=False, superuser=False, createdb=False,
                         createrole=False, replication=False, bypassrls=False)
            if failure is not None:
                state[failure] = False
            return proof

        def stop(*args):
            state['stops'] += 1
            state['alive'] = False

        boundary = SimpleNamespace(admit_runtime=lambda *a: None,
                                   start=lambda *a, **k: server,
                                   ready=ready, stop=stop,
                                   require_running=lambda *a: state['current'])
        owned = pg.PostgresOwnership(grant, dict(plan=plan,
                                     system_identifier='123456789'), boundary)
        return owned, state

    def assert_rejected(self, failure, code):
        owned, state = self.fixture(failure)
        with self.assertRaises(pg.PostgresBlocked) as caught:
            owned.start()
        self.assertEqual(caught.exception.code, code)
        self.assertIsNone(owned.server)
        self.assertEqual(state['stops'], 1)

    def test_revocation_during_sql_readiness(self):
        self.assert_rejected('granted', 'POSTGRES_IDENTITY_REJECTED')

    def test_storage_identity_lost_during_sql_readiness(self):
        self.assert_rejected('current', 'POSTGRES_IDENTITY_REJECTED')

    def test_owned_process_lost_during_sql_readiness(self):
        self.assert_rejected('alive', 'POSTGRES_PROCESS_REJECTED')

    def test_current_owned_process_is_returned_and_closed(self):
        owned, state = self.fixture(None)
        self.assertIs(owned.start(), owned)
        self.assertIs(owned.require_current(), True)
        owned.close()
        self.assertEqual(state['stops'], 1)
