"""Meta POC paper strategy executed by the Math service, viewed by Terminan."""
import http.client
import json
import sys
import threading
import types
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from unittest import mock

from terminan.paper import (ClosedMinute, ExecutionTrade, PaperEngine,
                            STRATEGIES, replay_paper)


def setUpModule():
    # Math is reached only via the real Math service (see math_service_peer).
    import math_service_peer
    math_service_peer.ensure()


T = datetime(2026, 10, 15, 12, 0, tzinfo=timezone.utc)


def minute(poc="100", at=T, complete=True):
    # POC is deliberately externally supplied by the Math owner.
    return ClosedMinute(at, D(poc), complete)


def trade(seconds, price, symbol="BTCUSDT"):
    return ExecutionTrade(symbol, T + timedelta(seconds=seconds), D(price))


class PaperMigrationTests(unittest.TestCase):
    def test_short_target_matches_meta_execution_fees_and_slippage(self):
        e = PaperEngine()
        e.enabled = True
        e.on_closed_minute("BTCUSDT", minute())
        e.on_trade(trade(61, "102"))
        self.assertEqual(e.positions["BTCUSDT"].side, "short")
        result = e.on_trade(trade(62, "100"))
        self.assertEqual(result.reason, "target")
        entry = D("102") * (D(1) - D("0.0002"))
        exit_price = D("100") * (D(1) + D("0.0002"))
        size = D("100") / entry
        gross = (entry - exit_price) * size
        fees = D("100") * D("0.0006") + size * exit_price * D("0.0006")
        self.assertEqual((result.entry, result.exit, result.gross, result.fees,
                          result.net), (entry, exit_price, gross, fees,
                                        gross - fees))
        self.assertNotIn("BTCUSDT", e.positions)
        self.assertEqual(e.fills, [result])

    def test_long_stop_gap_and_slippage_match_meta_source(self):
        e = PaperEngine()
        e.enabled = True
        e.on_closed_minute("BTCUSDT", minute())
        e.on_trade(trade(60, "98"))
        result = e.on_trade(trade(62, "95"))
        self.assertEqual(result.reason, "stop")
        self.assertEqual(result.entry, D("98") * D("1.0002"))
        self.assertEqual(result.exit, D("95") * D("0.9998"))
        self.assertLess(result.net, result.gross)

    def test_no_lookahead_next_minute_and_single_position(self):
        e = PaperEngine()
        e.enabled = True
        e.on_closed_minute("BTCUSDT", minute())
        e.on_trade(trade(121, "103"))
        self.assertEqual(e.positions, {})
        with self.assertRaises(ValueError):
            e.on_trade(trade(60, "98"))
        e = PaperEngine()
        e.enabled = True
        e.on_closed_minute("BTCUSDT", minute())
        e.on_trade(trade(60, "98"))
        e.on_trade(trade(61, "97.9"))
        self.assertEqual(len(e.positions), 1)
        self.assertEqual(len(e.fills), 0)

    def test_out_of_order_closed_minute_is_rejected(self):
        e = PaperEngine()
        e.on_closed_minute("BTCUSDT", minute(at=T + timedelta(minutes=1)))
        with self.assertRaises(ValueError):
            e.on_closed_minute("BTCUSDT", minute())

    def test_unclosed_minute_and_gap_fence_new_entries(self):
        e = PaperEngine()
        e.enabled = True
        e.on_closed_minute("BTCUSDT", minute())
        e.on_closed_minute("BTCUSDT", minute(complete=False))
        e.on_trade(trade(61, "103"))
        self.assertEqual(e.positions, {})
        e.on_closed_minute("BTCUSDT", minute())
        e.on_gap("BTCUSDT")
        e.on_trade(trade(61, "103"))
        self.assertEqual(e.positions, {})

    def test_disabled_default_and_invalid_prices_refused(self):
        e = PaperEngine()
        e.on_closed_minute("BTCUSDT", minute())
        e.on_trade(trade(61, "103"))
        self.assertEqual(e.positions, {})
        e.enabled = True
        for p in ("NaN", "Infinity", "0", "-1"):
            with self.subTest(price=p):
                with self.assertRaises(ValueError):
                    e.on_trade(trade(61, p))
        with self.assertRaises(ValueError):
            e.on_closed_minute("BTCUSDT", minute("NaN"))
        with self.assertRaises(ValueError):
            PaperEngine(notional=D("-1"))

    def test_execution_happens_in_math_not_in_terminan(self):
        import os
        from terminan import math_client, paper
        for name in ("apply_sizing", "ruin_stats", "trade_net_pnl", "Position"):
            self.assertFalse(hasattr(paper, name), name)
        e = PaperEngine()
        e.enabled = True
        with mock.patch.dict(os.environ, {"TERMINAN_MATH_URL": "http://127.0.0.1:9"}):
            with self.assertRaises(math_client.MathUnavailable):
                e.on_closed_minute("BTCUSDT", minute())
        e.on_closed_minute("BTCUSDT", minute())
        self.assertIsNotNone(e._session_id)
        e.close()
        self.assertIsNone(e._session_id)

    def test_running_rules_are_applied_by_math(self):
        e = PaperEngine()
        e.enabled = True
        e.on_closed_minute("BTCUSDT", minute())
        e.threshold = D("0.05")  # 102 is no longer 5% above POC 100
        e.on_trade(trade(61, "102"))
        self.assertEqual(e.positions, {})
        e.threshold = D("0.015")
        e.on_closed_minute("BTCUSDT", minute(at=T + timedelta(minutes=1)))
        e.on_trade(trade(121, "102"))
        self.assertEqual(e.positions["BTCUSDT"].side, "short")
        with self.assertRaises(ValueError):
            e.fee_rate = D("1")


def offline_request():
    start_ms = int(T.timestamp() * 1000)
    return {
        "schema": "terminan.paper.replay.v1",
        "run_id": "offline-001",
        "source": {
            "snapshot_sha256": "a" * 64,
            "as_of_ms": start_ms + 62000,
            "units": {"price": "quote/base", "volume": "base"},
        },
        "parameters": {},
        "events": [
            {
                "kind": "closed_minute", "event_ms": start_ms + 60000,
                "symbol": "BTCUSDT",
                "profile": [{"price": "100", "volume": "1"}], "close": "100",
            },
            {
                "kind": "trade", "event_ms": start_ms + 61000,
                "symbol": "BTCUSDT", "price": "102",
            },
            {
                "kind": "trade", "event_ms": start_ms + 62000,
                "symbol": "BTCUSDT", "price": "100",
            },
        ],
    }


def replay_without_math(request):
    """Replay that must be answered from the durable ledger, not by Math."""
    with mock.patch("terminan.math_client.paper_replay",
                    side_effect=AssertionError("Math must not be invoked")):
        return replay_paper(request)


class OfflinePaperApiTests(unittest.TestCase):
    def test_single_registry_object_used_for_offline_executor(self):
        from terminan.contracts import StrategyRegistry
        self.assertIsInstance(STRATEGIES, StrategyRegistry)
        registered = STRATEGIES.discover()
        self.assertEqual(len(registered), 1)
        self.assertIs(registered[0].implementation, PaperEngine)
        self.assertEqual(registered[0].id, "meta.poc.next_minute")
        explicit = offline_request()
        explicit["strategy"] = {
            "id": registered[0].id, "version": registered[0].version
        }
        result = replay_paper(explicit)
        self.assertEqual(result["strategy"]["version"], "1")
        self.assertEqual(len(result["fills"]), 1)

    def test_replay_has_stable_digest_and_no_order_authority(self):
        request = offline_request()
        first = replay_paper(request)
        second = replay_paper(request)
        self.assertEqual(first, second)
        self.assertEqual(first["schema"], "terminan.paper.result.v1")
        self.assertEqual(first["strategy"]["id"], "meta.poc.next_minute")
        self.assertEqual(first["strategy"]["version"], "1")
        self.assertEqual(len(first["strategy"]["fingerprint"]), 64)

        self.assertEqual(first["status"], "OFFLINE_UNATTESTED")
        self.assertFalse(first["trading_authorized"])
        self.assertFalse(first["execution_authority"])
        self.assertEqual(first["events_processed"], 3)
        self.assertEqual(len(first["fills"]), 1)
        self.assertEqual(first["fills"][0]["reason"], "target")
        self.assertEqual(first["open_positions"], {})
        self.assertEqual(len(first["result_sha256"]), 64)

    def test_reject_bad_source_order_symbol_or_input(self):
        base = offline_request()
        invalid = [
            {**base, "schema": "terminan.live.order.v1"},
            {**base, "source": {**base["source"], "snapshot_sha256": "short"}},
            {**base, "events": [base["events"][2], base["events"][0]]},
            {**base, "events": [{**base["events"][1], "symbol": "../ETH"}]},
            {**base, "events": [{**base["events"][0], "event_ms":
                                base["events"][0]["event_ms"] + 1}]},
            {**base, "events": [base["events"][0]] * 1025},
            {**base, "parameters": {"live_orders": "true"}},
            {**base, "strategy": {"id": "unapproved", "version": "1"}},
            {**base, "strategy": {"id": "meta.poc.next_minute",
                                  "version": "unreviewed"}},
            {**base, "strategy": {"id": "meta.poc.next_minute",
                                  "version": "1", "orders": True}},

        ]
        for request in invalid:
            with self.subTest(case=str(request)[:90]):
                with self.assertRaises(ValueError):
                    replay_paper(request)

    def test_single_existing_terminal_renders_offline_paper_route(self):
        from importlib.resources import files
        html = files("terminan").joinpath("index.html").read_text(
            encoding="utf-8")
        for marker in ("id=\"paperinput\"", "id=\"paperrun\"",
                       "/api/paper/replay", "OFFLINE / UNATTESTED"):
            self.assertIn(marker, html)
        self.assertNotIn("submitOrder(", html)
        self.assertNotIn("createOrder(", html)

    def test_same_origin_http_paper_replay_and_forbidden_order_endpoint(self):
        from http.server import ThreadingHTTPServer
        from terminan.server import Handler

        with mock.patch.object(Handler, "log_message", return_value=None):
            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            server.daemon_threads = True
            worker = threading.Thread(target=server.serve_forever,
                                      daemon=True)
            worker.start()
            try:
                def post(path, payload, *, origin=None):
                    conn = http.client.HTTPConnection(
                        "127.0.0.1", server.server_port, timeout=3)
                    headers = {"Content-Type": "application/json"}
                    if origin is not None:
                        headers["Origin"] = origin
                    try:
                        conn.request("POST", path, body=json.dumps(payload),
                                     headers=headers)
                        response = conn.getresponse()
                        return response.status, json.loads(response.read()) \
                            if response.status != 404 else None
                    finally:
                        conn.close()
                status, response = post("/api/paper/replay", offline_request())
                self.assertEqual(status, 200)
                self.assertEqual(response["status"], "OFFLINE_UNATTESTED")
                self.assertEqual(len(response["fills"]), 1)
                rejected, _ = post("/api/paper/replay", offline_request(),
                                   origin="http://attacker.invalid")
                self.assertEqual(rejected, 400)
                not_found, _ = post("/api/orders", offline_request())
                self.assertEqual(not_found, 404)
            finally:
                server.shutdown()
                server.server_close()
                worker.join(timeout=3)
                self.assertFalse(worker.is_alive())


if __name__ == "__main__":
    unittest.main()
