"""market_data research handoff uses the same producer policy as grid/research_handoff.py.

The absorbed market_data copy previously required producer 'terminan' (UI owner), which
refused every real Math handoff. Both validators must agree for every producer.
"""
import copy
import importlib
import sys
import types
import uuid

import pytest

import grid.research_handoff as grid_handoff

md_handoff = None
digest = None


@pytest.fixture(autouse=True)
def market_data_handoff(monkeypatch):
    """market_data.provenance imports the Math public API market_math at module load.

    The receipt digest used here does not call it; when Math is not installed a
    double that refuses any call is used, and the imported modules are discarded.
    """
    global md_handoff, digest
    names = ("market_data.provenance", "market_data.research_handoff")
    stubbed = False
    try:
        importlib.import_module("market_math")
    except ImportError:
        stubbed = True
        double = types.ModuleType("market_math")
        def historical_aggregate_integrity(row):
            raise AssertionError("not used by research handoff validation")
        double.historical_aggregate_integrity = historical_aggregate_integrity
        monkeypatch.setitem(sys.modules, "market_math", double)
        for name in names:
            monkeypatch.delitem(sys.modules, name, raising=False)
    md_handoff = importlib.import_module("market_data.research_handoff")
    digest = importlib.import_module("market_data.provenance").digest
    yield
    if stubbed:
        # Drop modules bound to the double; monkeypatch then restores any originals.
        for name in names:
            sys.modules.pop(name, None)


def handoff(producer):
    r = dict(api_version={"major": 1, "minor": 1}, producer=producer, producer_identity="fixture",
             source_revision="a" * 40, producer_epoch=str(uuid.uuid4()), run_id=str(uuid.uuid4()), mode="HISTORICAL",
             execution_authority=False,
             dataset=dict(fingerprint="b" * 64, source_identity="fixture", market_type="linear", symbol="BTCUSDT",
                          timeframe="1m", start_ms=0, end_ms=60000, coverage="COMPLETE", missing_data=[]),
             strategy={"id": "fixture", "version": "1", "fingerprint": "a" * 64, "parameters": {}},
             model={"kind": "synthetic", "version": "1"},
             execution_assumptions={"fees": 1, "slippage": 0, "execution": "none"}, metrics={"x": 1},
             completed_at_ms=60001)
    r["completion_receipt"] = digest(r)
    return r, {("fixture", "a" * 40, r["run_id"], r["completion_receipt"])}


def test_producer_allowlist_matches_grid():
    assert md_handoff.RESEARCH_PRODUCERS == grid_handoff.RESEARCH_PRODUCERS == frozenset({"math", "strattester"})
    assert isinstance(md_handoff.RESEARCH_PRODUCERS, frozenset)


@pytest.mark.parametrize("producer", ["math", "strattester"])
def test_math_and_legacy_producers_accepted_without_trading(producer):
    r, trust = handoff(producer)
    out = md_handoff.accept_handoff(r, trust)
    assert out["status"] == "ACCEPTED_HISTORICAL"
    assert out["trading_authorized"] is False and out["execution_authority"] is False
    assert md_handoff.accept_handoff(r, set())["reason"] == "SOURCE_IDENTITY_UNATTESTED"


@pytest.mark.parametrize("producer", ["terminan", "meta_analyse", "grid", "market_data", "bybit-cluster-grid", "Math", "", None, 1, ["math"]])
def test_other_producers_refused(producer):
    r, trust = handoff(producer)
    out = md_handoff.accept_handoff(r, trust)
    assert out["status"] == "UNAVAILABLE" and out["execution_authority"] is False


@pytest.mark.parametrize("producer", ["math", "strattester", "terminan", "meta_analyse", "Math", None])
def test_market_data_and_grid_validators_agree(producer):
    r, trust = handoff(producer)
    assert md_handoff.accept_handoff(copy.deepcopy(r), trust)["status"] == grid_handoff.accept_handoff(copy.deepcopy(r), trust)["status"]


def test_math_handoff_still_requires_trust_and_no_execution_authority():
    r, trust = handoff("math")
    r["execution_authority"] = True
    assert md_handoff.accept_handoff(r, trust)["status"] == "UNAVAILABLE"
