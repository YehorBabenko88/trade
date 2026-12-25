"""Read-only orchestrator views of the «Стратегии на истории» tab (Grid mocked)."""
import http.client
import json
import threading
import unittest
import uuid
from contextlib import closing
from http.server import ThreadingHTTPServer
from unittest import mock

from terminan import data, research_reports, system

CID = str(uuid.UUID(int=7))
ORCH = {"orchestrations": [{"orchestration_id": "a" * 64, "name": "pilot", "engine": "plain", "status": "AWAITING_DECISIONS",
                            "waiting": "AWAITING_OPERATOR_DECISIONS", "paused": False,
                            "estimate": {"evaluations": 2160, "core_hours": {"low": 1.2, "high": 18.0},
                                         "wall_hours": {"low": 0.3, "high": 4.5}, "cores": 4,
                                         "cpu_seconds_per_evaluation": {"basis": "ASSUMED_NO_MEASUREMENT"},
                                         "window": {"start_ms": 1}},
                            "proposals": [{"node": "time_series", "source": "llm", "chain": "ts.ar_forecast",
                                           "status": "REVIEWED", "verdict": "CANDIDATE_FOR_HOLDOUT", "campaign_id": CID,
                                           "spec_sha256": "b" * 64, "pre_review_reasons": []}]}]}


class ResearchReports(unittest.TestCase):
    def test_orchestrations_are_compacted_and_read_only(self):
        with mock.patch.object(data, "grid_endpoint", return_value=("http", "grid", 80, "")), \
                mock.patch.object(data, "grid_call", return_value=ORCH) as call:
            out = research_reports.orchestrations(500)
        call.assert_called_once_with("GET", "/research/v1/orchestrations", limit=research_reports.MAX_LIMIT)
        o = out["orchestrations"][0]
        self.assertEqual(o["estimate"]["evaluations"], 2160)
        self.assertNotIn("window", o["estimate"])
        self.assertEqual(o["hypotheses"][0]["campaign_id"], CID)
        self.assertNotIn("spec_sha256", o["hypotheses"][0])
        self.assertFalse(out["trading_authorized"])
        with mock.patch.object(data, "grid_endpoint", return_value=None):
            self.assertEqual(research_reports.orchestrations(), {"configured": False, "orchestrations": []})

    def test_campaign_report_validates_the_id_and_maps_404(self):
        with self.assertRaises(ValueError):
            research_reports.campaign_report("../../control")
        with mock.patch.object(data, "grid_endpoint", return_value=("http", "grid", 80, "")), \
                mock.patch.object(data, "grid_call", return_value={"verdict": "X"}) as call:
            self.assertEqual(research_reports.campaign_report(CID.upper()), {"verdict": "X"})
        call.assert_called_once_with("GET", f"/research/v1/campaigns/{CID}/report")
        with mock.patch.object(data, "grid_endpoint", return_value=("http", "grid", 80, "")), \
                mock.patch.object(data, "grid_call", side_effect=data.GridRefused(404)):
            with self.assertRaises(system.NotFound):
                research_reports.campaign_report(CID)

    def test_routes_script_and_container_are_served(self):
        from terminan.server import Handler
        with mock.patch.object(Handler, "log_message"), ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server, \
                mock.patch.object(data, "grid_endpoint", return_value=("http", "grid", 80, "")), \
                mock.patch.object(data, "grid_call", return_value=ORCH):
            worker = threading.Thread(target=server.serve_forever)
            worker.start()
            try:
                def fetch(route):
                    with closing(http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)) as c:
                        c.request("GET", route)
                        r = c.getresponse()
                        return r.status, r.getheader("Content-Type"), r.read()
                status, kind, body = fetch("/static/strategy_reports.js")
                self.assertEqual((status, kind), (200, "text/javascript; charset=utf-8"))
                self.assertIn(b"window.TradeStrategyReports", body)
                page = fetch("/")[2]
                self.assertIn(b'<div id="orchestrator-reports" class="muted">', page)
                self.assertEqual(page.count(b'<script src="/static/strategy_reports.js" defer></script>'), 1)
                status, _, body = fetch("/api/research/orchestrations?limit=5")
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(body)["orchestrations"][0]["name"], "pilot")
                self.assertEqual(fetch("/api/research/campaign-report?id=nope")[0], 400)
            finally:
                server.shutdown()
                worker.join()


if __name__ == "__main__":
    unittest.main()
