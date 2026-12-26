"""Entry-guard reports for Terminan: read only, from the configured directory, bounded, one symbol at a time."""
import asyncio
import json

import pytest
from fastapi import HTTPException

from grid import entry_guards
from grid.entry_guards import build_router, read_report, shape


def report(symbol="BTCUSDT", **kw):
    cond = {"condition": "level_present", "check": "level_present", "source": "signals.py:1", "claim": "a level",
            "policy": False, "entries": 3, "pass": 1, "fail": 1, "unknown": 1, "violation_share": .5,
            "violation_share_of_all": .3333, "unknown_share": .3333,
            "examples": [{"entry": "2026-01-01 00:00", "observed": {"x": 1}}] * 9, "unknown_examples": [], "secret": "x"}
    doc = {"schema": "math.entry-guards.v1", "symbol": symbol, "generated_at": "2026-12-26T00:00:00+00:00",
           "first": "2026-01-01", "through": "2026-02-01", "minutes": 100, "book_rows": 0,
           "strategies": [{"strategy": "SWEEP_RECLAIM/15m", "entries": 3, "verdict": "VIOLATIONS", "verdict_ru": "найдены нарушения",
                           "policy_verdict": None, "conditions": [cond]},
                          {"strategy": "bogus", "verdict": "TRADE_NOW"}],
           "contracts": [{"strategy": "SWEEP_RECLAIM/15m"}], "trading_authorized": True}
    doc.update(kw)
    return doc


def test_shape_keeps_known_fields_and_never_authorizes_trading():
    out = shape(report(), "BTCUSDT")
    assert out["trading_authorized"] is False
    assert [s["strategy"] for s in out["strategies"]] == ["SWEEP_RECLAIM/15m"]
    row, = out["strategies"][0]["conditions"]
    assert "secret" not in row and len(row["examples"]) == entry_guards.MAX_EXAMPLES
    assert shape(report(), "ETHUSDT") is None
    assert shape(report(schema="other"), "BTCUSDT") is None
    brief = shape(report(), "BTCUSDT", details=False)
    assert "examples" not in brief["strategies"][0]["conditions"][0] and brief["contracts"] is None


def test_reads_the_symbol_folder_first_then_the_root(tmp_path):
    (tmp_path / "ETHUSDT").mkdir()
    (tmp_path / "ETHUSDT" / "entry-guards.json").write_text(json.dumps(report("ETHUSDT")), encoding="utf-8")
    (tmp_path / "entry-guards.json").write_text(json.dumps(report("BTCUSDT")), encoding="utf-8")
    assert read_report(tmp_path, "ETHUSDT")["symbol"] == "ETHUSDT"
    assert read_report(tmp_path, "BTCUSDT")["symbol"] == "BTCUSDT"
    with pytest.raises(HTTPException) as e:
        read_report(tmp_path, "SOLUSDT")
    assert e.value.status_code == 404
    (tmp_path / "entry-guards.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(HTTPException) as e:
        read_report(tmp_path, "BTCUSDT")
    assert e.value.status_code == 502


def test_too_large_report_is_refused(tmp_path, monkeypatch):
    (tmp_path / "entry-guards.json").write_text(json.dumps(report()), encoding="utf-8")
    monkeypatch.setattr(entry_guards, "MAX_BYTES", 10)
    with pytest.raises(HTTPException) as e:
        read_report(tmp_path, "BTCUSDT")
    assert e.value.status_code == 413


def test_endpoint_needs_the_read_token_a_valid_symbol_and_a_configured_directory(tmp_path):
    (tmp_path / "entry-guards.json").write_text(json.dumps(report()), encoding="utf-8")
    seen = []
    route, = [r.endpoint for r in build_router(lambda: str(tmp_path), seen.append).routes]
    out = asyncio.run(route(symbol="BTCUSDT", details=True, x_grid_token="tok"))
    assert seen == ["tok"] and out["strategies"][0]["verdict"] == "VIOLATIONS"
    with pytest.raises(HTTPException) as e:
        asyncio.run(route(symbol="../etc", details=True, x_grid_token="tok"))
    assert e.value.status_code == 400

    def refuse(token):
        raise HTTPException(401, "no")
    route, = [r.endpoint for r in build_router(lambda: str(tmp_path), refuse).routes]
    with pytest.raises(HTTPException) as e:
        asyncio.run(route(symbol="BTCUSDT", details=True, x_grid_token=""))
    assert e.value.status_code == 401
    route, = [r.endpoint for r in build_router(lambda: "", lambda t: None).routes]
    with pytest.raises(HTTPException) as e:
        asyncio.run(route(symbol="BTCUSDT", details=True, x_grid_token=""))
    assert e.value.status_code == 404


def test_the_coordinator_serves_it():
    from grid import coordinator
    paths = set()
    for r in coordinator.app.routes:            # FastAPI keeps an included router as one entry
        for x in getattr(getattr(r, "original_router", None), "routes", [r]):
            paths.add(getattr(x, "path", None))
    assert "/research/v1/entry-guards" in paths and "/market/v1/level-reactions" in paths
