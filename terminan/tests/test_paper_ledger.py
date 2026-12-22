import copy
import http.client
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import types
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Barrier, Thread
from unittest.mock import patch

from terminan.contracts import StrategyRegistry
from terminan.paper import STRATEGIES, replay_paper
from terminan.paper_ledger import PaperReplayLedger, ReplayConflict
from terminan.server import Handler
from test_paper import offline_request, replay_without_math


def setUpModule():
    # Math is reached only via the real Math service (see math_service_peer).
    import math_service_peer
    math_service_peer.ensure()



class PaperReplayLedgerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "receipts.sqlite3"
        self.env = patch.dict(os.environ, {"TERMINAN_PAPER_LEDGER": str(self.path)})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.request = offline_request()

    def test_opt_in_replay_survives_reopen_and_math_unavailability(self):

        first = replay_paper(self.request)
        self.assertEqual(first["status"], "OFFLINE_UNATTESTED")
        self.assertFalse(first["trading_authorized"])
        self.assertEqual(first, PaperReplayLedger(self.path).read(
            first["run_id"], first["request_sha256"]))
        self.assertEqual(first, replay_without_math(self.request))

    def test_changed_request_cannot_overwrite_run(self):
        original = replay_paper(self.request)
        different = copy.deepcopy(self.request)
        different["parameters"]["notional"] = "200"
        with self.assertRaises(ReplayConflict):
            replay_paper(different)
        self.assertEqual(original, replay_paper(self.request))

    def test_committed_receipt_survives_disabled_strategy(self):
        definition, = STRATEGIES.discover()
        self.request["strategy"] = {"id": definition.id, "version": definition.version}
        original = replay_paper(self.request)
        registry = StrategyRegistry()
        registry.register(definition)
        registry.set_enabled(definition.id, definition.version, False)


        with patch("terminan.paper.STRATEGIES", registry):
            self.assertEqual(original, replay_without_math(self.request))
            with self.assertRaisesRegex(ValueError, "strategy not registered or disabled"):
                replay_without_math(dict(self.request, run_id="new-run"))

    def test_restore_backup_preserves_committed_receipt_and_conflict(self):
        original = replay_paper(self.request)
        backup_path = self.path.with_name("restored.sqlite3")
        with closing(sqlite3.connect(self.path)) as source, \
                closing(sqlite3.connect(backup_path)) as backup:
            source.backup(backup)
            self.assertEqual(backup.execute("PRAGMA integrity_check").fetchone(), ("ok",))


        with patch.dict(os.environ, {"TERMINAN_PAPER_LEDGER": str(backup_path)}):
            self.assertEqual(original, replay_without_math(self.request))
            different = dict(self.request, parameters={"notional": "200"})
            with self.assertRaises(ReplayConflict):
                replay_without_math(different)

    def test_abrupt_writer_exit_rolls_back_partial_publication(self):
        original = replay_paper(self.request)
        crash = """
import os
import sqlite3
import sys

database = sqlite3.connect(sys.argv[1])
database.execute("BEGIN IMMEDIATE")
database.execute("INSERT INTO paper_replay_receipts VALUES (?, ?, ?)",
                 ("interrupted", "partial", "{}"))
os._exit(42)
"""
        child = subprocess.run([sys.executable, "-c", crash, str(self.path)],
                               timeout=10, check=False)
        self.assertEqual(child.returncode, 42)
        self.assertEqual(original, replay_paper(self.request))
        result = replay_paper(dict(self.request, run_id="interrupted"))
        self.assertEqual(result["run_id"], "interrupted")

    def test_failed_replay_leaves_run_id_available(self):
        with self.assertRaises(ValueError):
            invalid = dict(self.request, events=[{"kind": "unknown"}])
            replay_paper(invalid)
        self.assertEqual(len(replay_paper(self.request)["fills"]), 1)

    def test_concurrent_different_requests_leave_only_winner(self):
        barrier = Barrier(2)
        different = copy.deepcopy(self.request)
        different["parameters"]["notional"] = "200"

        from terminan import math_client
        real = math_client.paper_replay

        def both_in_math(request):  # both runs reach the real Math service
            barrier.wait(timeout=5)
            return real(request)

        def attempt(request):
            try:
                return replay_paper(request)
            except ReplayConflict:
                return None

        with patch("terminan.math_client.paper_replay", both_in_math), \
                ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, (self.request, different)))
        receipts = [result for result in results if result is not None]
        self.assertEqual(len(receipts), 1)
        receipt = receipts[0]
        self.assertEqual(receipt, PaperReplayLedger(self.path).read(
            receipt["run_id"], receipt["request_sha256"]))

    def test_modified_result_is_rejected(self):
        original = replay_paper(self.request)
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("UPDATE paper_replay_receipts SET receipt = ?",
                               (json.dumps(dict(original, status="LIVE")),))
        with self.assertRaisesRegex(RuntimeError, "receipt integrity"):
            replay_paper(self.request)

    def test_existing_foreign_database_is_left_untouched(self):
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("CREATE TABLE legacy_history(value TEXT)")
            connection.execute("INSERT INTO legacy_history VALUES ('keep')")
        with self.assertRaisesRegex(RuntimeError, "dedicated"):
            replay_paper(self.request)
        with closing(sqlite3.connect(self.path)) as connection:
            self.assertEqual(connection.execute(
                "SELECT name FROM sqlite_schema WHERE type='table'"
            ).fetchall(), [("legacy_history",)])
            self.assertEqual(connection.execute(
                "SELECT value FROM legacy_history"
            ).fetchall(), [("keep",)])

    def test_http_replay_returns_same_receipt_after_server_restart(self):
        def post(math_allowed, request):
            forbid = patch("terminan.math_client.paper_replay",
                           side_effect=AssertionError("Math must not be invoked"))
            with (patch.dict({}) if math_allowed else forbid), \
                    patch.object(Handler, "log_message"):
                with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
                    worker = Thread(target=server.serve_forever)
                    worker.start()
                    try:
                        with closing(http.client.HTTPConnection(
                            "127.0.0.1", server.server_port, timeout=5
                        )) as client:
                            client.request("POST", "/api/paper/replay",
                                           body=json.dumps(request),
                                           headers={"Content-Type": "application/json"})
                            with client.getresponse() as response:
                                return response.status, json.load(response)
                    finally:
                        server.shutdown()
                        worker.join()


        for invalid in (float("nan"), float("inf"), float("-inf")):
            rejected = dict(self.request, parameters={"notional": invalid})
            self.assertEqual(post(False, rejected)[0], 400)
        self.assertFalse(self.path.exists())
        status, first = post(True, self.request)
        self.assertEqual(status, 200)
        self.assertEqual(len(first["fills"]), 1)
        self.assertEqual(post(False, self.request), (200, first))
        changed = dict(self.request, parameters={"notional": "200"})
        self.assertEqual(post(False, changed)[0], 400)

    def _comparison_request(self):
        request = copy.deepcopy(self.request)
        request["comparison"] = {
            "schema": "terminan.grid.comparison.v1",
            "dataset_id": "73f663a0-3991-4ee5-9c01-0238a4e97270",
            "dataset_hash": "b" * 64,
            "strategy_name": "meta.poc.next_minute",
            "setup": "POC",
            "variant": "BASE",
            "fold": 2,
            "comparison_group": request["run_id"] + ":BTCUSDT:POC",
            "symbol": "BTCUSDT",
        }
        return request

    def test_legacy_base_fold_context_is_inert_and_recoverable(self):
        request = self._comparison_request()
        receipt = replay_paper(request)
        self.assertEqual(receipt["status"], "OFFLINE_UNATTESTED")
        self.assertFalse(receipt["trading_authorized"])
        self.assertEqual(receipt["comparison"]["variant"], "BASE")
        self.assertEqual(receipt["comparison"]["fold"], 2)
        self.assertFalse(receipt["comparison"]["dataset_qualified"])
        self.assertEqual(receipt["comparison"]["strategy_executed"],
                         "meta.poc.next_minute")
        self.assertEqual(receipt["comparison"]["status"],
                         "CALLER_SUPPLIED_UNATTESTED")
        self.assertEqual(receipt["comparison"]["history_requirements"], [
            {"dataset": "public_trades", "timeframes": [],
             "required": True, "coverage_verified": False},
            {"dataset": "candles", "timeframes": ["1m"],
             "required": False, "coverage_verified": False},
        ])
        self.assertEqual(receipt["receipt_checkpoint"], {
            "state": "COMPLETE_RESULT_ONLY",
            "resumable": False,
            "events_processed": len(request["events"]),
            "request_sha256": receipt["request_sha256"],
        })
        self.assertEqual(receipt, PaperReplayLedger(self.path).read(
            request["run_id"], receipt["request_sha256"]))
        self.assertEqual(receipt, replay_without_math(request))

    def test_fold_context_participates_in_immutable_receipt_identity(self):
        request = self._comparison_request()
        receipt = replay_paper(request)
        modified = copy.deepcopy(request)
        modified["comparison"]["fold"] = 3
        with self.assertRaises(ReplayConflict):
            replay_paper(modified)
        self.assertEqual(replay_paper(request), receipt)

    def test_unimplemented_grid_variants_and_mismatched_scope_rejected(self):
        request = self._comparison_request()
        for variant in ("REGIME", "MARKOV", "REGIME_MARKOV", "ML",
                        "ML_MARKOV", "OTHER"):
            with self.subTest(variant=variant):
                invalid = copy.deepcopy(request)
                invalid["comparison"]["variant"] = variant
                with self.assertRaises(ValueError):
                    replay_paper(invalid)
        for change in (
            {"strategy_name": "other.strategy"},
            {"setup": "BREAKOUT"},
            {"symbol": "ETHUSDT"},
            {"comparison_group": "unverified-group"},
            {"dataset_hash": "not-a-valid-digest"},
            {"fold": -1},
            {"fold": True},
            {"dataset_id": "../outside"},
        ):
            with self.subTest(change=change):
                invalid = copy.deepcopy(request)
                invalid["comparison"].update(change)
                with self.assertRaises(ValueError):
                    replay_paper(invalid)
        null_context = copy.deepcopy(request)
        null_context["comparison"] = None
        with self.assertRaises(ValueError):
            replay_paper(null_context)
        resumed_as_input = copy.deepcopy(request)
        resumed_as_input["checkpoint"] = {"state": "COMPLETE_RESULT_ONLY"}
        with self.assertRaises(ValueError):
            replay_paper(resumed_as_input)
        self.assertFalse(self.path.exists())

    def test_grid_ui_is_present_alongside_durable_paper_api(self):
        from importlib.resources import files
        html = files("terminan").joinpath("index.html").read_text(
            encoding="utf-8")
        for required in ('id="grid-quality"', 'id="grid-check"',
                         "/api/grid/source", "/api/paper/replay"):
            self.assertIn(required, html)
        self.assertIn("TERMINAN_GRID_URL", html)
        self.assertNotIn("submitOrder(", html)
        self.assertNotIn("createOrder(", html)
        self.assertEqual(len(replay_paper(self.request)["fills"]), 1)
