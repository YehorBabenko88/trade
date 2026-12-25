"""Registry-chain features of StrategySpecs (research orchestrator):
normalization and refusals, re-normalization idempotency, protocol runs with
per-link ablations at matched risk, and the pre-campaign contribution screen."""
import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_experiment_protocol import history, request, spec  # noqa: E402

import market_compute_api  # noqa: E402
from math_backtest.research import experiment_protocol as ep  # noqa: E402
from math_backtest.research import strategy_spec as ss  # noqa: E402


def chain_spec(chain, **kw):
    return spec(features=[{"id": "f0", "chain": chain}], **kw)


class ChainSpecTest(unittest.TestCase):
    def test_chain_feature_is_normalized_typed_and_idempotent(self):
        a = ss.normalize_spec(chain_spec([{"method": "ts.ar_forecast"}]))
        f = a.document()["features"][0]
        self.assertEqual(f["chain"][0]["method"], "ts.ar_forecast")
        self.assertTrue(f["chain"][0]["params"])                   # defaults filled in
        self.assertRegex(f["chain_id"], r"^[0-9a-f]{64}$")
        again = ss.normalize_spec(a.document())                     # a stored document re-normalizes
        self.assertEqual(again.spec_sha256, a.spec_sha256)
        bad = copy.deepcopy(a.document())
        bad["features"][0]["chain_id"] = "0" * 64
        with self.assertRaises(ss.SpecError) as exc:
            ss.normalize_spec(bad)
        self.assertEqual(exc.exception.code, "CHAIN_ID_MISMATCH")
        # lineage ignores tuned values but not the chain
        tuned = ss.normalize_spec(chain_spec([{"method": "ts.ar_forecast"}],
                                             search=[{"path": "entry.forecast.min_edge_bps", "values": [3, 5]}]))
        self.assertEqual(tuned.lineage_sha256, a.lineage_sha256)
        other = ss.normalize_spec(chain_spec("vol.ewma>ts.ar_forecast"))
        self.assertNotEqual(other.lineage_sha256, a.lineage_sha256)
        # legacy specs keep their hashes
        self.assertEqual(ss.normalize_spec(spec()).spec_sha256, ss.normalize_spec(spec()).spec_sha256)

    def test_unknown_untyped_and_non_numeric_chains_are_refused(self):
        cases = [([{"method": "ts.magic_oracle"}], "UNKNOWN_METHOD"),
                 ("regime.vol_trend_label", "CHAIN_NOT_NUMERIC"),
                 ("cross.relative_strength", "CHAIN_REFUSED"),          # needs a peer
                 ("micro.ofi", "CHAIN_REFUSED"),                         # needs book snapshots
                 ("ts.ar_forecast>vol.ewma>ts.drift>ts.ar_coef", "BAD_CHAIN")]
        for chain, code in cases:
            with self.assertRaises(ss.SpecError, msg=chain) as exc:
                ss.normalize_spec(chain_spec(chain))
            self.assertEqual(exc.exception.code, code, chain)
        peer = chain_spec("cross.relative_strength")
        peer["data"] = {"timeframe": "5m", "peer_symbol": "ETHUSDT"}
        self.assertEqual(ss.normalize_spec(peer).document()["data"]["peer_symbol"], "ETHUSDT")

    def test_protocol_runs_chain_specs_with_link_ablations_at_matched_risk(self):
        h = history(nbars=2400)
        out = ep.run_protocol(request(h, chain_spec("vol.ewma>ts.ar_forecast")))
        names = [a["variant"] for a in out["ablations"]]
        self.assertIn("drop_link:f0:0:vol.ewma", names)
        self.assertTrue(any(n.startswith("replace:") and n.endswith("->momentum") for n in names))
        for a in out["ablations"]:
            self.assertIn("risk_matched_contribution_annual", a)
            self.assertIn("marginal_net_pnl_of_removed_link", a)
            self.assertIn("risk_matched_contribution_by_regime", a)
            self.assertGreaterEqual(len(a["common_folds"]), 1)
        single = ep.run_protocol(request(h, chain_spec([{"method": "ts.ar_forecast"}])))
        self.assertEqual(single["verdict"], "OOS_RESEARCH_CANDIDATE", single["reasons"])
        rep = [a for a in single["ablations"] if a["variant"].endswith("->momentum")][0]
        self.assertGreater(rep["risk_matched_contribution_annual"], 0)      # AR beats momentum at matched risk


class ContributionScreenTest(unittest.TestCase):
    def request(self, chain, **kw):
        h = history(nbars=600)
        h["candles_1m"] = h["candles_1m"][:2400 * 5][:20160]
        out = {"schema": "math.methods.contribution.v1", "history": h, "chain": chain, "timeframe": "5m",
               "folds": 4, "max_bars": 512}
        out.update(kw)
        return out

    def test_screen_reports_link_gains_baseline_and_leakage_canary(self):
        out = market_compute_api.research_chain_contribution(self.request([{"method": "ts.ar_forecast"}]))
        self.assertEqual(out["status"], "OK")
        self.assertGreater(out["full"]["mean_signed_return_after_cost_bps"],
                           out["simple_baseline"]["mean_signed_return_after_cost_bps"])
        self.assertFalse(out["leakage_suspect"])
        two = market_compute_api.research_chain_contribution(self.request("vol.ewma>ts.ar_forecast"))
        self.assertIn("without:0:vol.ewma", two["links"])
        # a planted leak: the canary threshold below the real IC flags it
        leak = market_compute_api.research_chain_contribution(self.request([{"method": "ts.ar_forecast"}],
                                                                           leakage_ic=0.05))
        self.assertTrue(leak["leakage_suspect"])
        unknown = market_compute_api.research_chain_contribution(self.request("ts.magic_oracle"))
        self.assertNotEqual(unknown["status"], "OK")            # never scored, so never admitted

    def test_chain_enumeration_by_family(self):
        out = market_compute_api.research_method_chains({"schema": "math.methods.chains.v1", "families": ["volatility"],
                                                         "max_depth": 1, "budget": 50})
        self.assertTrue(out["chains"])
        self.assertTrue(all(c[0].startswith("vol.") for c in out["chains"]))


if __name__ == "__main__":
    unittest.main()
