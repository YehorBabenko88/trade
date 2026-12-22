"""Research handoffs come from the compute owner Math after donor dissolution."""
import pytest
from grid.provenance import digest
from grid.research_handoff import RESEARCH_PRODUCERS, accept_handoff
from tests.test_source_provenance import handoff


def signed(producer):
    r = handoff(); r.pop("completion_receipt"); r["producer"] = producer
    r["completion_receipt"] = digest(r)
    return r, {("fixture", "a" * 40, r["run_id"], r["completion_receipt"])}


@pytest.mark.parametrize("producer", ["math", "strattester"])
def test_math_and_legacy_producers_accepted_without_trading(producer):
    r, trust = signed(producer)
    out = accept_handoff(r, trust)
    assert out["status"] == "ACCEPTED_HISTORICAL" and out["trading_authorized"] is False
    assert accept_handoff(r, set())["reason"] == "SOURCE_IDENTITY_UNATTESTED"


@pytest.mark.parametrize("producer", ["terminan", "meta_analyse", "grid", "bybit-cluster-grid", "Math", "", None, 1, ["math"]])
def test_other_producers_refused(producer):
    r, trust = signed(producer)
    assert accept_handoff(r, trust)["status"] == "UNAVAILABLE"


def test_producer_allowlist_is_frozen():
    assert RESEARCH_PRODUCERS == frozenset({"math", "strattester"})
    assert isinstance(RESEARCH_PRODUCERS, frozenset)


def test_coordinator_records_bundle_source():
    src = open("grid/coordinator.py", encoding="utf-8").read()
    assert '"handoff_source":str(payload.get("source") or "strattester")' in src
    assert '"handoff_source":"strattester"' not in src
