"""Offline Meta paper fixture delivery into Terminan's journal.

Ported from donor meta_analyse gpt/f-meta-artifact-guard-20261126 (902db7e)
tests/test_offline_paper_delivery.py, blob ecc4479b5298529d0e6ba78e1a3c6f6b93b02819:
pytest -> unittest, monkeypatch -> unittest.mock, imports moved to
unified_system.donor_retirement. Tests that drive Terminan's journal are
skipped unless Terminan is importable (installed or UNIFIED_TEST_TERMINAN_ROOT);
the refusal tests run everywhere because they fail before Terminan is loaded.
"""
from contextlib import closing
from hashlib import sha256
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from donor_retirement_doubles import load_terminan
from unified_system.donor_retirement.offline_paper_delivery import deliver


def source(tmp_path, *, mutate=None):
    events = [
        ("enabled", "00:00:00", {"enabled": True}),
        ("closed_minute", "00:00:00", {"poc": "100", "complete": True}),
        ("trade", "00:01:01", {"price": "102"}),
        ("trade", "00:01:02", {"price": "100"}),
    ]
    payload = {
        "schema": "meta.paper.source.v1",
        "source_id": "meta-fixture",
        "symbol": "BTCUSDT",
        "events": [
            {"schema": "terminan.paper.event.v1", "sequence": sequence,
             "kind": kind, "event_time": f"2026-11-19T{clock}+00:00", **values}
            for sequence, (kind, clock, values) in enumerate(events, 1)
        ],
    }
    if mutate:
        mutate(payload)
    path = tmp_path / "source.json"
    raw = json.dumps(payload).encode()
    path.write_bytes(raw)
    return path, sha256(raw).hexdigest()


class _Tmp(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)


class TerminanOfflineDeliveryTests(_Tmp):
    def setUp(self):
        if not load_terminan():
            self.skipTest("Terminan paper journal not importable "
                          "(set UNIFIED_TEST_TERMINAN_ROOT)")
        super().setUp()

    def test_reopened_delivery_recovers_one_fill_and_same_cursor(self):
        from terminan.paper_journal import PaperJournal

        for after_commit in (False, True):
            with self.subTest(after_commit=after_commit):
                case = self.tmp / str(after_commit)
                case.mkdir()
                path, digest = source(case)
                target = case / "ledger.sqlite3"
                submit = PaperJournal.submit

                def interrupted(journal, event):
                    if event["sequence"] != 4:
                        return submit(journal, event)
                    if after_commit:
                        submit(journal, event)
                    raise OSError("interrupted delivery")

                with mock.patch.object(PaperJournal, "submit", interrupted):
                    with self.assertRaisesRegex(OSError, "interrupted delivery"):
                        deliver(path, digest, target)

                receipt = deliver(path, digest, target)
                self.assertEqual(receipt["checkpoint"], 4)
                self.assertEqual(receipt["fill_count"], 1)
                self.assertEqual(receipt["source_sha256"], digest)
                self.assertEqual(deliver(path, digest, target), receipt)
                self.assertEqual(sha256(path.read_bytes()).hexdigest(), digest)

                restored = case / "restored.sqlite3"
                with closing(sqlite3.connect(target)) as original, \
                        closing(sqlite3.connect(restored)) as backup:
                    original.backup(backup)
                self.assertEqual(deliver(path, digest, restored), receipt)

    def test_conflicting_durable_checkpoint_cannot_advance(self):
        from terminan.paper_journal import PaperJournal
        from terminan.paper_ledger import PaperReplayLedger

        path, digest = source(self.tmp)
        payload = json.loads(path.read_bytes())
        target = self.tmp / "ledger.sqlite3"
        journal = PaperJournal(PaperReplayLedger(target), "meta-fixture",
                               f"meta-offline-{digest}", "BTCUSDT")
        original = journal.submit(dict(payload["events"][0], enabled=False))
        with self.assertRaisesRegex(RuntimeError, "checkpoint disagrees"):
            deliver(path, digest, target)
        self.assertEqual(journal.read_checkpoint(), original)


class OfflineSourceRefusalTests(_Tmp):
    def test_changed_source_is_refused_before_creating_ledger(self):
        path, digest = source(self.tmp)
        path.write_bytes(path.read_bytes() + b" ")
        target = self.tmp / "ledger.sqlite3"
        with self.assertRaisesRegex(ValueError, "source digest mismatch"):
            deliver(path, digest, target)
        self.assertFalse(target.exists())

    def test_invalid_envelopes_are_refused_before_creating_ledger(self):
        cases = {
            "wrong schema": (lambda p: p.update(schema="meta.paper.source.v2"),
                             "invalid offline paper source envelope"),
            "extra key": (lambda p: p.update(live=True),
                          "invalid offline paper source envelope"),
            "no events": (lambda p: p.update(events=[]), "requires events"),
            "gap": (lambda p: p["events"].pop(1), "sequence must be contiguous"),
            "bool sequence": (lambda p: p["events"][0].update(sequence=True),
                              "sequence must be contiguous"),
        }
        for label, (mutate, error) in cases.items():
            with self.subTest(label):
                case = self.tmp / label.replace(" ", "-")
                case.mkdir()
                path, digest = source(case, mutate=mutate)
                target = case / "ledger.sqlite3"
                with self.assertRaisesRegex(ValueError, error):
                    deliver(path, digest, target)
                self.assertFalse(target.exists())

    def test_oversized_source_is_refused(self):
        path = self.tmp / "big.json"
        path.write_bytes(b" " * (8 * 1024 * 1024 + 1))
        with self.assertRaisesRegex(ValueError, "byte limit"):
            deliver(path, sha256(path.read_bytes()).hexdigest(), self.tmp / "l.sqlite3")
        self.assertFalse((self.tmp / "l.sqlite3").exists())


if __name__ == "__main__":
    unittest.main()
