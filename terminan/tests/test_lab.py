"""Research lab: /api/lab/* against the real Math peer. The Claude HTTP call is
always mocked (no network); without ANTHROPIC_API_KEY the prompt is returned."""
import http.client
import json
import math
import os
import random
import threading
import unittest
from contextlib import closing, contextmanager
from http.server import ThreadingHTTPServer
from unittest import mock

from terminan import data, lab
from test_data import FakeGrid

MINUTE = 60_000
END = 1_767_700_000_000 // (60 * MINUTE) * (60 * MINUTE)


def setUpModule():
    import math_service_peer
    math_service_peer.ensure()


def candles(n=900, tf_ms=MINUTE, seed=5):
    rng = random.Random(seed)
    price, out = 100.0, []
    for i in range(n):
        price *= math.exp(0.002 * math.sin(i / 9) + rng.gauss(0, 0.001))
        out.append({"t": END - (n - i) * tf_ms, "o": f"{price:.6f}", "h": f"{price * 1.001:.6f}",
                    "l": f"{price * 0.999:.6f}", "c": f"{price:.6f}", "v": "3", "complete": True})
    out.append({**out[-1], "t": END, "complete": False})  # the open bar is never used
    return out


def region(start=-120, stop=-60):
    times = [END + i * MINUTE for i in range(start, stop)]
    return {"schema": "math.geometry.region.v1", "id": "sel-1", "source_mode": "trajectory",
            "symbol": "BTCUSDT", "timeframe": "1m", "window_end_ms": times[-1], "open_times": times,
            "points": [[math.sin(i / 5), math.cos(i / 5), i / 60] for i in range(len(times))],
            "point_times": times}


HYPOTHESIS = {"id": "lag-up", "title": "Positive lag-1", "rationale": "Momentum persists briefly.",
              "timeframe": "5m", "window": 16, "direction": "long", "horizon_bars": 2,
              "when": [{"kind": "method", "method": "lag1", "region": None, "op": ">", "threshold": 0.8,
                        "threshold_kind": "train_quantile"}]}


def claude_message(text, stop="end_turn", model="claude-opus-5-6"):
    return json.dumps({"id": "msg_1", "type": "message", "role": "assistant", "model": model,
                       "stop_reason": stop, "content": [{"type": "text", "text": text}],
                       "usage": {"input_tokens": 1200, "output_tokens": 300}}).encode()


class LabGrid(FakeGrid):
    def __init__(self):
        super().__init__()
        self.candles = {"1m": candles(), "5m": candles(900, 5 * MINUTE, seed=6)}


@contextmanager
def lab_server():
    from terminan.server import Handler
    with mock.patch.object(Handler, "log_message"), ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever)
        worker.start()
        try:
            def post(route, body, headers=None):
                h = {"Content-Type": "application/json", "X-Terminan-Lab": "1", **(headers or {})}
                raw = json.dumps(body).encode()
                with closing(http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=60)) as c:
                    c.request("POST", route, body=raw, headers=h)
                    with c.getresponse() as r:
                        return r.status, json.load(r)
            yield post
        finally:
            server.shutdown()
            worker.join()


class AskClaudeTests(unittest.TestCase):
    def setUp(self):
        data.reset_caches()

    def ask(self, **extra):
        return lab.ask_claude({"regions": [region()], "results": [{"op": "similar", "status": "OK"}],
                               "question": "Что объединяет эти участки?", **extra})

    def test_without_a_key_the_prompt_is_returned_and_nothing_is_sent(self):
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": ""}), \
                mock.patch.object(lab, "_open", side_effect=AssertionError("no network")) as sent:
            out = self.ask()
        sent.assert_not_called()
        self.assertEqual(out["mode"], "PROMPT_ONLY")
        self.assertIn("region 0", out["prompt_markdown"])
        self.assertIn("Что объединяет эти участки?", out["prompt_markdown"])
        self.assertEqual(out["reply_schema"]["type"], "object")
        self.assertFalse(out["trading_authorized"])

    def test_with_a_key_the_reply_is_schema_validated(self):
        reply = {"summary": "two ideas", "notes": "falsified if OOS mean <= 0",
                 "hypotheses": [HYPOTHESIS,
                                {**HYPOTHESIS, "id": "bad-method", "when": [{**HYPOTHESIS["when"][0], "method": "alpha_magic"}]},
                                {**HYPOTHESIS, "id": "codey", "rationale": "__import__('os')"}]}
        seen = {}

        def fake_open(request, timeout):
            seen["url"], seen["headers"] = request.full_url, dict(request.header_items())
            seen["body"], seen["timeout"] = json.loads(request.data), timeout
            return 200, claude_message(json.dumps(reply))

        secret = "sk-ant-test-" + "k" * 20
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": secret, "TERMINAN_CLAUDE_MODEL": ""}), \
                mock.patch.object(lab, "_open", side_effect=fake_open):
            out = self.ask()
        self.assertEqual(seen["url"], "https://api.anthropic.com/v1/messages")
        self.assertEqual(seen["headers"]["X-api-key"], secret)
        self.assertEqual(seen["headers"]["Anthropic-version"], lab.CLAUDE_API_VERSION)
        self.assertEqual(seen["body"]["model"], "claude-opus-5-6")
        self.assertEqual(seen["body"]["output_config"]["format"]["type"], "json_schema")
        self.assertEqual(seen["body"]["fallbacks"], "default")
        self.assertNotIn(secret, json.dumps(out))
        self.assertEqual(out["mode"], "CLAUDE")
        self.assertEqual([h["id"] for h in out["accepted"]], ["lag-up"])
        self.assertEqual(sorted(r["reason"] for r in out["rejected"]), ["CODE_LIKE_STRING", "UNKNOWN_METHOD"])
        self.assertEqual(out["usage"], {"input_tokens": 1200, "output_tokens": 300})

    def test_bad_replies_are_rejected_with_a_reason(self):
        cases = [(200, claude_message("this is not json"), "REPLY_NOT_JSON"),
                 (200, claude_message("{}", stop="refusal"), "CLAUDE_STOP_REFUSAL"),
                 (200, claude_message("{\"a\":", stop="max_tokens"), "CLAUDE_STOP_MAX_TOKENS"),
                 (401, b'{"type":"error","error":{"type":"authentication_error","message":"x"}}', "CLAUDE_HTTP_401"),
                 (200, claude_message(json.dumps({"hypotheses": "rm -rf"})), "REPLY_WITHOUT_HYPOTHESES")]
        for status, raw, reason in cases:
            with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-ant-test-" + "k" * 20}), \
                    mock.patch.object(lab, "_open", return_value=(status, raw)):
                out = self.ask()
            self.assertEqual(out["mode"], "CLAUDE_REJECTED", reason)
            self.assertTrue(out["reason"].startswith(reason), (out["reason"], reason))
            self.assertEqual(out["accepted"], [])
            self.assertIn("prompt_markdown", out)

    def test_model_is_configurable_and_validated(self):
        with mock.patch.dict(os.environ, {"TERMINAN_CLAUDE_MODEL": "claude-sonnet-5-6"}):
            self.assertEqual(lab.claude_model(), "claude-sonnet-5-6")
        with mock.patch.dict(os.environ, {"TERMINAN_CLAUDE_MODEL": "x; rm -rf /"}):
            with self.assertRaises(ValueError):
                lab.claude_model()
        body = lab.claude_request_body("p", {"type": "object"}, "claude-haiku-5-5")
        self.assertNotIn("fallbacks", body)

    def test_pasted_reply_is_validated(self):
        out = lab.validate_reply({"reply": json.dumps({"summary": "", "notes": "", "hypotheses": [HYPOTHESIS]}),
                                  "region_count": 1})
        self.assertEqual(len(out["accepted"]), 1)
        with self.assertRaises(ValueError):
            lab.validate_reply({"reply": "{not json", "region_count": 1})


class LabRouteTests(unittest.TestCase):
    def setUp(self):
        data.reset_caches()

    def test_compose_test_and_fantasize_through_grid_and_math(self):
        grid = LabGrid()
        with grid.serve(), lab_server() as post:
            status, out = post("/api/lab/compose", {"regions": [region()], "ops": [
                {"op": "similar", "region": 0, "horizon": 3, "top": 5},
                {"op": "transfer", "region": 0, "method": "ssa"}]})
            self.assertEqual(status, 200, out)
            self.assertEqual(out["schema"], "math.geometry.compose.result.v1")
            self.assertEqual(out["results"][0]["status"], "OK")
            # Audit T-1: without Grid's count of earlier tests the test is refused,
            # not run with 0 prior tests (an understated multiple-testing correction).
            with mock.patch.object(data, "grid_call", side_effect=data.GridUnavailable("x")):
                status, refused = post("/api/lab/hypothesis-test", {"symbol": "BTCUSDT", "hypotheses": [HYPOTHESIS],
                                                                     "regions": [region()]})
                self.assertEqual((status, refused), (409, {"error": "PRIOR_TESTS_UNAVAILABLE"}))
                status, refused = post("/api/lab/hypothesis-test", {"symbol": "BTCUSDT", "hypotheses": [HYPOTHESIS],
                                                                     "regions": [region()], "prior_tests_override": -1})
                self.assertEqual(status, 400, refused)
                # The operator may state the count explicitly; the result records it.
                status, tested = post("/api/lab/hypothesis-test", {"symbol": "BTCUSDT", "hypotheses": [HYPOTHESIS],
                                                                    "regions": [region()], "prior_tests_override": 12})
            self.assertEqual(status, 200, tested)
            self.assertEqual((tested["prior_tests_source"], tested["prior_tests_override"], tested["prior_tests"]),
                             ("OPERATOR_OVERRIDE", 12, 12))
            self.assertIn(tested["results"][0]["status"], ("NO_PREDICTIVE_EVIDENCE", "INSUFFICIENT_DATA",
                                                           "OOS_RESEARCH_CANDIDATE"))
            self.assertFalse(tested["trading_authorized"])
            with mock.patch.object(data, "grid_call", return_value={"tested_hypotheses": 40}):
                status, fant = post("/api/lab/fantasize", {"symbol": "BTCUSDT", "timeframe": "5m",
                                                           "regions": [], "horizons": [2]})
            self.assertEqual(status, 200, fant)
            self.assertEqual(fant["prior_tests"], 40)
            self.assertEqual(fant["prior_tests_source"], "GRID_RESEARCH_LAB")
            self.assertNotIn("prior_tests_override", fant)
            self.assertEqual(fant["trial_count"], fant["planned_hypotheses"] + 40)
            status, refused = post("/api/lab/compose", {"regions": [region()], "ops": [{"op": "exec"}]})
            self.assertEqual((status, refused["error"]), (400, "UNKNOWN_OP"))

    def test_provenance_and_unknown_actions(self):
        with lab_server() as post:
            self.assertEqual(post("/api/lab/ask-claude", {}, {"X-Terminan-Lab": "0"})[0], 403)
            self.assertEqual(post("/api/lab/ask-claude", {}, {"Origin": "http://evil.example"})[0], 403)
            self.assertEqual(post("/api/lab/run-shell", {})[0], 404)

    def test_lab_script_is_served_and_mounted_in_the_3d_panel(self):
        from terminan.server import Handler
        with mock.patch.object(Handler, "log_message"), ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            worker = threading.Thread(target=server.serve_forever)
            worker.start()
            try:
                def fetch(route):
                    with closing(http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)) as c:
                        c.request("GET", route)
                        r = c.getresponse()
                        return r.status, r.getheader("Content-Type"), r.read()
                status, kind, body = fetch("/static/lab.js")
                self.assertEqual((status, kind), (200, "text/javascript; charset=utf-8"))
                self.assertIn(b"window.TradeLab = api", body)
                page = fetch("/")[2]
                self.assertIn(b'<div id="lab-root"></div><script src="/static/lab.js" defer></script>', page)
                self.assertLess(page.index(b'id="geo-summary"'), page.index(b'id="lab-root"'))
            finally:
                server.shutdown()
                worker.join()

    def test_saves_without_operator_token_are_refused_locally(self):
        env = {"TERMINAN_GRID_URL": "http://127.0.0.1:9", "TERMINAN_GRID_TOKEN": "read-token-" + "r" * 20,
               "TERMINAN_GRID_OPERATOR_TOKEN": ""}
        with mock.patch.dict(os.environ, env), mock.patch.object(data, "grid_call") as grid_call:
            for action in (lambda: lab.save({"kind": "region", "symbol": "BTCUSDT", "title": "t", "body": region()}),
                           lambda: lab.delete({"item_id": "a" * 32})):
                with self.assertRaises(lab.LabRefused) as refused:
                    action()
                self.assertEqual((refused.exception.status, refused.exception.code),
                                 (403, "OPERATOR_TOKEN_NOT_CONFIGURED"))
        grid_call.assert_not_called()

    def test_saves_use_the_operator_token_and_reads_the_read_token(self):
        calls = []

        def grid_call(method, path, payload=None, max_bytes=None, token=None, **params):
            calls.append((method, path, token, params))
            return {"schema": "grid.research-lab.items.v1", "items": []}

        env = {"TERMINAN_GRID_URL": "http://127.0.0.1:9", "TERMINAN_GRID_TOKEN": "read-token-" + "r" * 20,
               "TERMINAN_GRID_OPERATOR_TOKEN": "operator-token-" + "o" * 20}
        with mock.patch.dict(os.environ, env), mock.patch.object(data, "grid_call", side_effect=grid_call):
            lab.save({"kind": "region", "symbol": "BTCUSDT", "title": "t", "body": region()})
            lab.items("BTCUSDT", "region")
            lab.delete({"item_id": "a" * 32})
            with self.assertRaises(ValueError):
                lab.save({"kind": "order", "symbol": "BTCUSDT", "body": {}})
        self.assertEqual(calls[0][:3], ("POST", "/research-lab/items", env["TERMINAN_GRID_OPERATOR_TOKEN"]))
        self.assertEqual(calls[1][:3], ("GET", "/research-lab/items", None))
        self.assertEqual(calls[2][:3], ("POST", "/research-lab/items/delete", env["TERMINAN_GRID_OPERATOR_TOKEN"]))


if __name__ == "__main__":
    unittest.main()
