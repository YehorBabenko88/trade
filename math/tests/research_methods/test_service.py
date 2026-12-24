"""Typed inputs from history documents, contribution helper, composition
wiring and the Math service routes."""
import copy
import http.client
import json
import threading

import pytest

import math_service
from math_research_methods import default_registry
from math_research_methods import typesys as T
from math_research_methods.contribution import incremental_contribution, next_returns, walk_forward_folds
from math_research_methods.inputs import book_document_from_grid_rows, build_sources
from math_research_methods.service import methods_chains, methods_evaluate

from .helpers import ar1, history

TOKEN = "t" * 40


def test_sources_are_as_of_and_gaps_stay_none():
    h = history(n=300)
    h["candles_1m"].pop(100)
    h["trade_aggregates_1m"].pop(100)
    built = build_sources(h, "1m", as_of_ms=250 * 60000)
    src = built["sources"]
    assert built["times"][-1] == 249 * 60000          # bar 249 closes exactly at as_of
    assert src[T.PRICE_SERIES][1][100] is None and src[T.RETURN_SERIES][1][100] is None
    assert src[T.RETURN_SERIES][1][101] is None and src[T.TRADE_TAPE][1][100] is None
    five = build_sources(h, "5m", as_of_ms=250 * 60000)
    assert five["sources"][T.TRADE_TAPE][1][20] is None    # bucket 100..104 misses a minute
    assert five["sources"][T.TRADE_TAPE][1][21] is not None


def test_book_converter_and_no_snapshot_from_after_the_bar_close():
    from datetime import datetime, timezone
    rows = [{"ts": datetime.fromtimestamp(t / 1000, timezone.utc), "best_bid": 99.9, "best_ask": 100.1,
             "bid_depth": 4, "ask_depth": 2} for t in (30_000, 61_000, 119_999)]
    doc = book_document_from_grid_rows("BTCUSDT", rows)
    assert doc["schema"] == "math.book-snapshots.v1" and doc["snapshots"][0]["t"] == 30_000
    h = history(n=5)
    built = build_sources(h, "1m", as_of_ms=120_000, book=doc)
    series = built["sources"][T.BOOK_SNAPSHOT_SERIES][1]
    assert series[0]["bid_size"] == 4 and series[1] is not None
    late = copy.deepcopy(doc)
    late["snapshots"] = [{"t": 60_000, "bid": 1.0, "ask": 2.0, "bid_size": 1.0, "ask_size": 1.0}]
    assert build_sources(h, "1m", as_of_ms=120_000, book=late)["sources"][T.BOOK_SNAPSHOT_SERIES][1][0] is None
    with pytest.raises(ValueError):
        build_sources(h, "1m", book={"schema": "x"})


def test_contribution_reports_each_link_on_the_same_folds():
    xs = ar1(700, 0.5, seed=12, sigma=10.0)
    prices, p = [], 100.0
    import math
    for v in xs:
        p *= math.exp(v / 1e4)
        prices.append(p)
    sources = {T.RETURN_SERIES: ("bps", [None] + xs[1:]), T.PRICE_SERIES: ("price", prices)}
    targets = next_returns(sources)
    folds = walk_forward_folds(len(xs), folds=3, min_train=200)
    out = incremental_contribution(default_registry(), ["ts.forecast_persistence", "ts.forecast_mean"],
                                   sources, targets, folds)
    assert out["status"] == "OK" and out["common_support_rows"] > 400
    v = out["variants"]
    assert v["full"]["status"] == "EVALUATED"
    # Removing the mean link leaves persistence, which predicts AR(1) data better:
    # the mean link's contribution is negative in every fold.
    drop_mean = v["without:1:ts.forecast_mean"]["contribution_vs_full"]
    assert all(d is not None and d["mse_reduction_by_link"] < 0 for d in drop_mean)
    assert v["prefix:0"]["status"] == "EVALUATED"
    bad = incremental_contribution(default_registry(), ["vol.ewma", "vol.target_scale"], sources, targets, folds)
    assert bad["variants"]["without:0:vol.ewma"]["status"] == "NOT_TYPECHECKABLE"


def test_evaluate_route_function_matches_registry_and_is_as_of():
    h = history(n=600)
    peer = history("ETHUSDT", n=600, seed=3)
    req = {"schema": "math.methods.evaluate.v1", "history": h, "peer_history": peer,
           "chain": [{"method": "cross.spread"}, {"method": "cross.spread_z", "params": {"window": 32}}],
           "as_of_ms": 500 * 60000, "points": 32, "mapping": "logistic"}
    out = methods_evaluate(req)
    json.dumps(out, allow_nan=False)
    assert out["values"][-1]["known_at_ms"] == 500 * 60000
    assert set(out["qualification_digests"]) == {"cross.spread", "cross.spread_z"}
    assert out["plan"]["output"] == {"type": "ScalarFeature", "unit": "zscore"}
    changed = copy.deepcopy(req)
    for r in changed["history"]["candles_1m"][500:]:
        r["close"] = str(float(r["close"]) * 3)
        r["high"] = str(float(r["high"]) * 3)
        r["open"] = str(float(r["open"]) * 3)
        r["low"] = str(float(r["low"]) * 3)
    assert methods_evaluate(changed)["values"] == out["values"]
    with pytest.raises(ValueError):
        methods_evaluate(dict(req, chain=["os.system"]))
    with pytest.raises(ValueError):
        methods_evaluate(dict(req, points=10_000))


def test_chains_route_function_is_bounded_and_counted():
    out = methods_chains({"schema": "math.methods.chains.v1", "sources": ["ReturnSeries", "PriceSeries"],
                          "max_depth": 2, "budget": 5})
    assert out["returned"] == 5 and out["count"] > 5
    with pytest.raises(ValueError):
        methods_chains({"schema": "math.methods.chains.v1", "max_depth": 9})
    with pytest.raises(ValueError):
        methods_chains({"schema": "math.methods.chains.v1", "sources": ["Secrets"]})


def test_series_composition_runs_registry_chains_and_mappings():
    from math_backtest.research.series_composition import compose
    base = {"schema": "math.series.composition.v1", "histories": [history(n=1200), history("ETHUSDT", n=1200, seed=4)],
            "parameters": {"timeframes": ["1m"]}}
    plain = compose(base)
    with_chain = copy.deepcopy(base)
    with_chain["parameters"].update(chains=[["vol.ewma", "ts.ar_coef"], ["cross.spread", "cross.spread_z"]],
                                    mapping="isotonic")
    out = compose(with_chain)
    run = out["runs"][0]
    assert out["trial_count"] == plain["trial_count"] // 11 * 13
    assert run["planned_hypotheses"] == 13
    methods = {n["method"] for n in run["graph"]}
    assert {"vol.ewma", "ts.ar_coef", "cross.spread", "cross.spread_z"} <= methods
    assert all(len(n["qualification_digest"]) == 64 for n in run["graph"] if "chain" in n)
    assert out["parameters"]["mapping"] == "isotonic" and out["run_id"] != plain["run_id"]
    # As-of: future prices cannot change the run with chains either.
    a = copy.deepcopy(with_chain)
    a["as_of_ms"] = 900 * 60000
    b = copy.deepcopy(a)
    for h in b["histories"]:
        for r in h["candles_1m"][900:]:
            for f in ("open", "high", "low", "close"):
                r[f] = str(float(r[f]) * 5)
    assert compose(a) == compose(b)
    with pytest.raises(ValueError, match="COMPOSITION_CHAIN"):
        compose(dict(base, parameters={"timeframes": ["1m"], "chains": [["micro.book_imbalance"]]}))
    with pytest.raises(ValueError, match="COMPOSITION_MAPPING"):
        compose(dict(base, parameters={"timeframes": ["1m"], "mapping": "magic"}))


@pytest.fixture
def server():
    srv = math_service.make_server(TOKEN, "127.0.0.1", 0)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv.server_address[1]
    srv.shutdown()
    srv.server_close()


def _call(port, method, path, body=None, token=TOKEN):
    con = http.client.HTTPConnection("127.0.0.1", port, timeout=120)
    headers = {"x-math-token": token} if token else {}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    con.request(method, path, body=data, headers=headers)
    res = con.getresponse()
    out = res.status, json.loads(res.read())
    con.close()
    return out


def test_http_routes_are_authenticated_bounded_and_typed(server):
    assert "/math/v1/methods/evaluate" in math_service.HEAVY_ROUTES
    assert "/math/v1/methods" in math_service.HEAVY_ROUTES
    assert _call(server, "GET", "/math/v1/methods", token=None)[0] == 401
    status, body = _call(server, "GET", "/math/v1/methods")
    assert status == 200 and body["schema"] == "math.methods.registry.v1"
    assert all(m["qualification_digest"] for m in body["methods"] if m["status"] == "QUALIFIED")
    status, body = _call(server, "POST", "/math/v1/methods/chains",
                         {"schema": "math.methods.chains.v1", "max_depth": 1, "budget": 3})
    assert status == 200 and body["returned"] == 3
    status, body = _call(server, "POST", "/math/v1/methods/evaluate",
                         {"schema": "math.methods.evaluate.v1", "history": history(n=300),
                          "chain": ["vol.ewma", "vol.target_scale"], "points": 8})
    assert status == 200 and len(body["values"]) == 8 and body["trading_authorized"] is False
    status, body = _call(server, "POST", "/math/v1/methods/evaluate",
                         {"schema": "math.methods.evaluate.v1", "history": history(n=300), "chain": ["x.y"]})
    assert status == 400 and body["error"] == "REQUEST_REFUSED"
