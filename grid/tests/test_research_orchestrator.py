"""Pure functions of the research orchestrator: plan estimate, plan contract,
reviewers (planted leakage / no-contribution cases), verdicts, prompts and the
Claude client (all HTTP mocked)."""
import io
import json

import pytest

from grid import research_llm as rl
from grid import research_orchestrator as ro


def test_plan_estimate_matches_the_pilot_arithmetic():
    est = ro.plan_estimate(30, 6, 3, 4, (2.0, 30.0, "ASSUMED"), 4)
    assert est["evaluations"] == 2160
    assert est["core_hours"] == {"low": 1.2, "high": 18.0}
    assert est["wall_hours"] == {"low": 0.3, "high": 4.5}
    assert est["cpu_seconds"] == {"low": 4320.0, "high": 64800.0}
    assert ro.plan_estimate(1, 1, 1, 2, (1.5, 1.5, "MEASURED:9"), 1)["evaluations"] == 2


def test_plan_contract_is_closed_and_bounded():
    base = {"symbols": ["BTCUSDT"]}
    p = ro.normalize_plan(base)
    assert p["folds"] == 4 and p["nodes"] == list(ro.NODES) and p["budget"] == ro.DEFAULT_BUDGET
    for bad, code in [({"bogus": 1}, "UNKNOWN_FIELD"), ({"symbols": []}, "BAD_SYMBOLS"),
                      ({"protocol": {"fold_index": 0}}, "BAD_PROTOCOL"),
                      ({"protocol": {"reveal_holdout": True}}, "BAD_PROTOCOL"),
                      ({"nodes": ["astrology"]}, "BAD_NODES"), ({"folds": 1}, "BAD_FOLDS"),
                      ({"budget": {"max_hypotheses": 0}}, "BAD_BUDGET"), ({"budget": {"gpu": 1}}, "BAD_BUDGET"),
                      ({"peer_symbol": "BTCUSDT"}, "BAD_PEER"), ({"start_ms": 1}, "BAD_WINDOW"),
                      ({"timeframes": ["7m"]}, "BAD_TIMEFRAMES"), ({"llm": "yes"}, "BAD_LLM")]:
        with pytest.raises(ro.OrchestratorRefused) as exc:
            ro.normalize_plan(dict(base, **bad))
        assert exc.value.code == code, bad
    # ids are stable and depend on the plan, not on key order
    a = ro.sha([ro.VERSION, "plain", ro.normalize_plan({"symbols": ["BTCUSDT"], "folds": 3})])
    b = ro.sha([ro.VERSION, "plain", ro.normalize_plan({"folds": 3, "symbols": ["BTCUSDT"]})])
    assert a == b and ro.stable_id(a, "n", "s", "d") == ro.stable_id(a, "n", "s", "d") != ro.stable_id(a, "n", "s", "e")


def _group(symbol="BTCUSDT", verdict="OOS_RESEARCH_CANDIDATE", dsr=0.99, spa=0.01, ablations=None, **oos):
    o = {"net_pnl": 50.0, "fees": 1.0, "spread_cost": 1.0, "slippage_cost": 1.0, "funding": 0.0, "trades": 40,
         "sharpe_annual": 2.0, "max_drawdown": 0.05}
    o.update(oos)
    return {"symbol": symbol, "timeframe": "5m", "verdict": verdict,
            "summary": {"oos": o, "dsr": {"deflated_sharpe_ratio": dsr}, "spa": {"spa_p_value": spa},
                        "attempts": {"trials_for_dsr": 7},
                        "baselines": {"buy_and_hold_vol": {"risk_matched_excess_annual": 0.2}},
                        "execution_assumptions": {"fills": 80, "spread_assumed": 80, "slippage_assumed": 0},
                        "ablations": ablations if ablations is not None else [
                            {"variant": "drop_link:f0:0:vol.ewma", "risk_matched_contribution_annual": 0.3,
                             "marginal_sharpe_of_removed_link": 0.5, "marginal_net_pnl_of_removed_link": 10.0,
                             "risk_matched_contribution_by_regime": {"calm": {"bars": 10, "annual": 0.1}}},
                            {"variant": "replace:vol.ewma>ts.ar_forecast->momentum",
                             "risk_matched_contribution_annual": 0.4}]}}


SPEC = {"cost_model": {"funding": "none", "perpetual": True, "max_book_participation": None},
        "sizing": {"capital": 10_000.0, "max_leverage": 2.0}}


def test_statistical_reviewer_passes_a_clean_candidate():
    groups = [_group(), _group("ETHUSDT")]
    out = ro.statistical_review(groups, SPEC, {}, 9, {"reasons": []}, 64)
    assert out["passed"], out
    table = ro.contribution_table(groups)
    layer = {l["variant"]: l for l in table["layers"]}["drop_link:f0:0:vol.ewma"]
    assert layer["kind"] == "math_link" and layer["positive_groups"] == 2
    assert layer["risk_matched_contribution_annual_mean"] == pytest.approx(0.3)
    assert layer["by_regime"] == {"calm": pytest.approx(0.1)}
    assert ro.hypothesis_verdict("DONE", out, ro.execution_review(groups, SPEC)) == "CANDIDATE_FOR_HOLDOUT"


def test_statistical_reviewer_rejects_planted_no_contribution_chain():
    bad = [{"variant": "drop_link:f0:0:vol.ewma", "risk_matched_contribution_annual": -0.1},
           {"variant": "replace:vol.ewma>ts.ar_forecast->momentum", "risk_matched_contribution_annual": 0.4}]
    groups = [_group(ablations=bad), _group("ETHUSDT", ablations=bad)]
    out = ro.statistical_review(groups, SPEC, {}, 9)
    assert not out["passed"] and "NO_CONTRIBUTION:drop_link:f0:0:vol.ewma" in out["reasons"]
    assert ro.hypothesis_verdict("DONE", out, {"passed": True}) == "REJECTED_NO_CONTRIBUTION"
    # positive on average but only in a minority of groups: still no contribution
    mixed = [_group(ablations=[{"variant": "drop_link:f0:1:x", "risk_matched_contribution_annual": 1.0},
                               {"variant": "replace:a->momentum", "risk_matched_contribution_annual": 1}]),
             _group("ETHUSDT", ablations=[{"variant": "drop_link:f0:1:x", "risk_matched_contribution_annual": -.1},
                                          {"variant": "replace:a->momentum", "risk_matched_contribution_annual": 1}]),
             _group("SOLUSDT", ablations=[{"variant": "drop_link:f0:1:x", "risk_matched_contribution_annual": -.1},
                                          {"variant": "replace:a->momentum", "risk_matched_contribution_annual": 1}])]
    assert "NO_CONTRIBUTION:drop_link:f0:1:x" in ro.statistical_review(mixed, SPEC, {}, 9)["reasons"]
    simple = [_group(ablations=[{"variant": "replace:ts.ar_forecast->momentum",
                                 "risk_matched_contribution_annual": -0.2}])]
    out = ro.statistical_review(simple, SPEC, {}, 9)
    assert ro.hypothesis_verdict("DONE", out, {"passed": True}) == "REJECTED_NOT_BETTER_THAN_SIMPLE"
    out = ro.statistical_review([_group(ablations=[])], SPEC, {}, 9)
    assert "ABLATIONS_MISSING" in out["reasons"]


def test_statistical_reviewer_rejects_planted_leakage_and_multiple_testing():
    groups = [_group()]
    out = ro.statistical_review(groups, SPEC, {"embargo_bars": 4}, 9, None, 64)
    assert "LEAKAGE_EMBARGO" in out["reasons"]
    assert ro.hypothesis_verdict("DONE", out, {"passed": True}) == "REJECTED_LEAKAGE"
    out = ro.statistical_review(groups, SPEC, {"holdout_fraction": 0.05}, 9)
    assert "LEAKAGE_HOLDOUT" in out["reasons"]
    out = ro.statistical_review(groups, SPEC, {}, 9, {"reasons": ["LEAKAGE_CANARY: |corr| = 0.9"]})
    assert "LEAKAGE_PRE_REVIEW" in out["reasons"]
    out = ro.statistical_review([_group(dsr=0.5, spa=0.4)], SPEC, {}, 400)
    assert {"DSR_BELOW_THRESHOLD", "SPA_NOT_SIGNIFICANT"} <= set(out["reasons"])
    assert out["checks"]["lineage_attempts"] == 400
    dep = [_group("BTCUSDT"), _group("ETHUSDT", verdict="REJECTED"), _group("SOLUSDT", verdict="REJECTED")]
    out = ro.statistical_review(dep, SPEC, {}, 9)
    assert "PROTOCOL_MAJORITY_NOT_CANDIDATE" in out["reasons"]
    assert "DEPENDENCE_FEW_INDEPENDENT_SYMBOLS" in out["reasons"]


def test_execution_reviewer_flags_bounded_assumptions_and_fails_thin_edges():
    out = ro.execution_review([_group()], SPEC)
    assert out["passed"] and "RELIES_ON_BOUNDED_SPREAD_ASSUMPTION" in out["flags"]
    assert "RELIES_ON_BOUNDED_SLIPPAGE_ASSUMPTION" not in out["flags"]
    thin = ro.execution_review([_group(net_pnl=2.0)], SPEC)
    assert not thin["passed"] and thin["reasons"][0].startswith("THIN_EDGE")
    dd = ro.execution_review([_group(max_drawdown=0.5)], SPEC)
    assert any(r.startswith("DRAWDOWN") for r in dd["reasons"])
    lev = ro.execution_review([_group()], dict(SPEC, sizing={"capital": 1.0, "max_leverage": 5.0}))
    assert any(r.startswith("LEVERAGE") for r in lev["reasons"])
    assert ro.hypothesis_verdict("DONE", {"passed": True, "reasons": []}, thin) == "REJECTED_EXECUTION"
    assert ro.hypothesis_verdict("FAILED", {"passed": True, "reasons": []}, thin) == "CAMPAIGN_FAILED"


WINDOW = {"screen": {"start_ms": 0, "end_ms": 1000, "first_test_ms": 600_000}}
DOC = {"horizon_bars": 1, "exit": {"max_holding_bars": 1}, "data": {"requires": {"trades": False}}}


def _screen(**kw):
    out = {"status": "OK", "bars": 600, "leakage_ic_next": 0.1, "leakage_suspect": False,
           "links": {"without:0:vol.ewma": {"return_gain_by_link_bps": 1.5}},
           "full": {"mean_signed_return_after_cost_bps": 3.0},
           "simple_baseline": {"mean_signed_return_after_cost_bps": 1.0}}
    out.update(kw)
    return out


def test_pre_review_screen_rejects_planted_cases():
    plan = ro.normalize_plan({"symbols": ["BTCUSDT"]})
    ok, reasons, score, _ = ro.pre_review(plan, DOC, _screen(), 64, WINDOW)
    assert ok and score == pytest.approx(2.0)
    ok, reasons, _, _ = ro.pre_review(plan, DOC, _screen(leakage_suspect=True, leakage_ic_next=0.95), 64, WINDOW)
    assert not ok and reasons[0].startswith("LEAKAGE_CANARY")
    ok, reasons, _, _ = ro.pre_review(plan, DOC, _screen(links={"without:0:vol.ewma": {"return_gain_by_link_bps": -2}}),
                                      64, WINDOW)
    assert reasons == ["NO_INCREMENTAL_CONTRIBUTION:without:0:vol.ewma"]
    ok, reasons, _, _ = ro.pre_review(plan, DOC, _screen(full={"mean_signed_return_after_cost_bps": 0.5}), 64, WINDOW)
    assert not ok and reasons[0].startswith("NOT_BETTER_THAN_SIMPLE_BASELINE")
    leaky = ro.normalize_plan({"symbols": ["BTCUSDT"], "protocol": {"embargo_bars": 2}})
    ok, reasons, _, _ = ro.pre_review(leaky, DOC, _screen(), 64, WINDOW)
    assert not ok and reasons[0].startswith("LEAKAGE_EMBARGO")
    overlap = {"screen": {"start_ms": 0, "end_ms": 700_000, "first_test_ms": 600_000}}
    ok, reasons, _, _ = ro.pre_review(plan, DOC, _screen(), 64, overlap)
    assert "LEAKAGE_SCREEN_WINDOW: the screen overlaps an out-of-sample fold" in reasons
    ok, reasons, _, _ = ro.pre_review(plan, DOC, None, 64, WINDOW)
    assert not ok and reasons == ["SCREEN_UNAVAILABLE"]


def test_formal_property_is_a_lean_lemma_for_bounded_short_chains():
    one = ro.formal_property([{"method": "vol.ewma", "params": {}}], [32])
    assert one["name"].startswith("OrcChainCausal_") and "rolling_prefix_only" in one["source"]
    two = ro.formal_property([{"method": "a", "params": {}}, {"method": "b", "params": {}}], [8, 16])
    assert "rolling_window_only" in two["source"] and "8 + 16 ≤ i + 2" in two["source"]
    assert "sorry" not in two["source"]
    assert ro.formal_property([{"method": "a", "params": {}}], [None]) is None      # full prefix: no claim
    out = ro.default_lean(one["name"], one["source"])
    assert out["status"] in ("PROVED", "FAILED", "UNAVAILABLE")


def test_prompts_carry_no_holdout_material():
    plan = ro.normalize_plan({"symbols": ["BTCUSDT"]})
    prior = [{"name": "x", "verdict": "OOS_RESEARCH_CANDIDATE", "holdout_state": "REVEALED", "oos_net_pnl": 3.0}]
    text = rl.proposal_prompt(plan, [{"name": "ts.ar_forecast", "family": "time_series", "inputs": "ReturnSeries",
                                      "output": "ScalarFeature/return"}], prior)
    assert "ts.ar_forecast" in text and "HOLDOUT_PASSED" not in text and "holdout_result" not in text
    with pytest.raises(rl.PromptLeak):
        rl.proposal_prompt(plan, [], [{"name": "x", "verdict": "HOLDOUT_PASSED"}])
    with pytest.raises(rl.PromptLeak):
        rl.explanation_prompt([{"hypothesis": "x", "final_verdict": "HOLDOUT_PASSED"}])
    with pytest.raises(rl.PromptLeak):
        rl.call_claude('{"metrics": {"bars": 1}}', None)


class _Resp(io.BytesIO):
    status = 200


def test_claude_client_uses_strict_schema_and_never_leaks_the_key(monkeypatch):
    seen = {}

    def fake_open(request, timeout):
        seen["url"], seen["headers"], seen["body"] = request.full_url, dict(request.header_items()), \
            json.loads(request.data)
        reply = {"hypotheses": []}
        return 200, json.dumps({"model": "claude-opus-5-6", "stop_reason": "end_turn",
                                "content": [{"type": "text", "text": json.dumps(reply)}],
                                "usage": {"input_tokens": 5, "output_tokens": 2}}).encode()
    monkeypatch.setattr(rl, "_open", fake_open)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert rl.call_claude("hello", None)["error"] == "NO_API_KEY" and not seen
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake-key")
    out = rl.call_claude("hello", rl.proposal_schema(ro.NODES))
    assert out["reply"] == {"hypotheses": []} and out["usage"] == {"input_tokens": 5, "output_tokens": 2}
    assert seen["url"] == rl.CLAUDE_URL
    fmt = seen["body"]["output_config"]["format"]
    assert fmt["type"] == "json_schema" and fmt["schema"]["additionalProperties"] is False
    assert "fake-key" not in json.dumps(out)

    def refused(request, timeout):
        return 200, json.dumps({"stop_reason": "refusal", "content": []}).encode()
    monkeypatch.setattr(rl, "_open", refused)
    assert rl.call_claude("hello", None)["error"] == "CLAUDE_STOP_REFUSAL"


def test_engine_selection(monkeypatch):
    monkeypatch.delenv(ro.ENGINE_ENV, raising=False)
    assert ro.engine_from_env() == "plain"
    monkeypatch.setenv(ro.ENGINE_ENV, "langgraph")
    assert ro.engine_from_env() == "langgraph"
    monkeypatch.setenv(ro.ENGINE_ENV, "crewai")
    with pytest.raises(ro.OrchestratorRefused):
        ro.engine_from_env()


def test_llm_hypothesis_is_converted_through_the_strict_shape():
    class C:
        seed = "a" * 64
        plan = ro.normalize_plan({"symbols": ["BTCUSDT"]})
    item = {"node": "regimes", "rationale": "r",
            "spec": {"name": "n", "features": [{"id": "f0", "chain": [{"method": "vol.ewma",
                                                                         "params": [{"name": "span", "value": 20}]}]}],
                     "entry": {"mode": "threshold", "side": "long",
                               "conditions": [{"feature": "f0", "op": ">", "threshold_kind": "train_quantile",
                                               "threshold": 0.8}]},
                     "exit": {"max_holding_bars": 3}}}
    (node, chain, raw), refusal = ro._llm_spec(C, item)
    assert refusal is None and node == "regimes" and chain == [{"method": "vol.ewma", "params": {"span": 20}}]
    assert raw["entry"]["mode"] == "threshold" and raw["exit"]["max_holding_bars"] == 3 and raw["search"] == []
    assert ro._llm_spec(C, {"spec": {"features": []}})[1] == "BAD_FEATURES"


def test_requires_come_from_the_registry_input_types_of_every_kind():
    plan = ro.normalize_plan({"symbols": ["BTCUSDT"], "peer_symbol": "ETHUSDT"})
    seed = "0" * 64
    cases = {"micro.trade_sign_imbalance": {"trades": True, "book": False},
             "micro.book_imbalance": {"trades": False, "book": True},
             "book.imbalance_zscore": {"trades": False, "book": True},
             "book.sig_breakout_eaten": {"trades": True, "book": True},
             "deriv.funding_zscore": {"trades": False, "book": False, "funding": True},
             "lvl.touch_reaction": {"trades": False, "book": False},
             "fp.extreme_delta": {"trades": False, "book": False, "footprint": True}}
    for method, want in cases.items():
        raw = ro.spec_template(seed, "orderbook", [{"method": method, "params": {}}], plan)
        got = raw["data"]["requires"]
        assert {k: got.get(k, False) for k in want} == want, (method, got)
        assert not any(v for k, v in got.items() if k not in want), (method, got)
    raw = ro.spec_template(seed, "time_series", [{"method": "cross.relative_strength", "params": {}}], plan)
    assert raw["data"]["peer_symbol"] == "ETHUSDT"


def test_every_new_node_has_sources_and_families_in_the_registry():
    from math_research_methods import default_registry
    reg = default_registry()
    for node in ("orderbook", "levels", "derivatives"):
        assert node in ro.NODES and node in ro.NODE_SOURCES
        out = reg.enumerate_chains({t: reg_unit(t) for t in ro.NODE_SOURCES[node]}, 1, 100,
                                   families=ro.NODE_FAMILIES[node])
        assert out["count"] > 0, node


def reg_unit(t):
    from math_research_methods import typesys as T
    return T.SOURCE_UNITS[t]


def test_a_spec_without_its_data_is_refused_not_tested():
    plan = ro.normalize_plan({"symbols": ["BTCUSDT"]})
    doc = {"horizon_bars": 1, "exit": {"max_holding_bars": 1}, "data": {"requires": {"book": True}}}
    none = {"trades": True, "funding": True, "book": False, "footprint": False}
    missing = ro.data_refusals(doc["data"]["requires"], none)
    assert missing == ["NO_BOOK_HISTORY: the window has no stored book data"]
    ok, reasons, score, checks = ro.pre_review(plan, doc, None, 4, WINDOW, missing)
    assert not ok and reasons[0].startswith("NO_BOOK_HISTORY") and score is None
    # stored books exist, but campaign jobs would not get them: still refused, with its own reason
    stored = dict(none, book=True)
    assert ro.data_refusals({"book": True}, stored)[0].startswith("BOOK_NOT_SERVED_TO_CAMPAIGNS")
    assert ro.data_refusals({"funding": True}, dict(none, funding=False))[0].startswith("NO_DERIVATIVES_HISTORY")
    assert ro.data_refusals({"trades": True, "funding": True}, none) == []


def test_unknown_methods_leave_the_refusal_to_math():
    requires, peer = ro.chain_requires(["ts.magic_oracle"])
    assert requires == {"trades": False, "book": False} and peer is False
