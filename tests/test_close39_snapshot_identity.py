import tempfile
import unittest
from pathlib import Path
from dataclasses import replace
from scheduler_components.durable import PreparationJournal, ReconciliationRequired
from scheduler_components.placement import Candidate, Policy, Resources


class SnapshotIdentity(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'preparation.sqlite'
        self.journal = PreparationJournal(self.path)
        self.addCleanup(self.journal.close)
        self.scope = dict(cluster_id='cluster', cluster_generation='g1', job_id='old',
                          dataset_id='dataset', source_id='source', partition_id='partition')
        self.new = dict(self.scope, job_id='new')
        self.req = Resources(1, 1, 0, 0, 0)
        self.node = Candidate('node', 'inc1', 'inc1', 100, 'scale1',
                              Resources(10, 10, 10, 10, 10), Resources(0, 0, 0, 0, 0))
        self.policy = Policy(10, 1000000, 1, 1)
        self.journal.enqueue(self.scope, self.req, 'scale1')
        self.assertEqual(self.prepare(self.scope, [self.node])['state'], 'PREPARED')
        self.journal.record_handoff(self.scope)
        self.original = self.journal.record_unknown(self.scope)
        self.journal.enqueue(self.new, self.req, 'scale1')

    def prepare(self, scope, nodes):
        return self.journal.prepare(scope, nodes, 100, self.policy,
                                    quorum_available=True, schedule_active=True)

    def test_conflicting_duplicate_filtered_before_rank_must_refuse(self):
        other = replace(self.node, benchmark_id='scale2', incarnation='inc2',
                        observation_incarnation='inc2')
        for i, nodes in enumerate(([other, self.node], [self.node, other])):
            scope = dict(self.new, job_id='new'+str(i))
            self.journal.enqueue(scope, self.req, 'scale1')
            before = self.journal.events()
            with self.subTest(order=[n.benchmark_id for n in nodes]):
                with self.assertRaises(ValueError):
                    self.prepare(scope, iter(nodes))
                self.assertEqual(self.journal.view(scope)['state'], 'QUEUED')
                self.assertIsNone(self.journal.view(scope)['request_id'])
                self.assertEqual(self.journal.events(), before)
                self.assertEqual(self.journal.view(self.scope), self.original)

    def test_duplicate_same_scale_already_refused(self):
        with self.assertRaises(ValueError):
            self.prepare(self.new, [self.node, self.node])
        self.assertEqual(self.journal.view(self.new)['state'], 'QUEUED')

    def test_unique_incompatible_scale_keeps_debt_and_no_new_hold(self):
        other = replace(self.node, benchmark_id='scale2')
        result = self.prepare(self.new, [other])
        self.assertEqual(result['state'], 'QUEUED')
        self.assertEqual(result['reason'], 'NO_ELIGIBLE_CAPACITY')
        self.assertEqual(self.journal.view(self.scope), self.original)
        with self.assertRaises(ReconciliationRequired):
            self.journal.cancel(self.scope)

    def test_unique_compatible_scale_still_prepares_without_authority(self):
        result = self.prepare(self.new, [self.node])
        self.assertEqual(result['state'], 'PREPARED')
        self.assertFalse(result['execution_authorized'])
        self.assertNotEqual(result['request_id'], self.original['request_id'])
        self.assertEqual(self.journal.view(self.scope), self.original)

    def test_reopen_original_unknown_and_refuse_conflict(self):
        self.journal.close()
        self.journal = PreparationJournal(self.path)
        self.addCleanup(self.journal.close)
        other = replace(self.node, benchmark_id='scale2')
        with self.assertRaises(ValueError):
            self.prepare(self.new, [other, self.node])
        self.assertEqual(self.journal.view(self.scope), self.original)
        self.assertEqual(self.journal.view(self.new)['state'], 'QUEUED')

if __name__ == '__main__':
    unittest.main()
