"""Registry: type checks, availability, enumeration counts, qualification gate."""
import json
import math
import random

import pytest

from math_research_methods import (MethodSpec, NotAvailable, Output, Param, QualificationError, Registry,
                                   default_registry, port, qualify)
from math_research_methods import typesys as T
from math_research_methods.engine import evaluate_plan
from math_research_methods.registry import _declared

from .helpers import ar1

SRC = {T.PRICE_SERIES: "price", T.RETURN_SERIES: "bps", T.OHLC_SERIES: "price", T.VOLUME_SERIES: "volume"}
X = port("x", T.RETURN_SERIES, T.SCALAR_FEATURE, units={"bps"})


def _mean_at(inputs, p):
    xs = inputs[0][-p["window"]:]
    if len(xs) < p["window"] or any(v is None for v in xs):
        return None
    return sum(xs) / len(xs)


def simple(name, at=_mean_at, **kw):
    base = dict(params={"window": Param(8, 2, 64)}, lookback=lambda p: p["window"])
    base.update(kw)
    inputs = base.pop("inputs", (X,))
    output = base.pop("output", Output(T.SCALAR_FEATURE, "bps"))
    return MethodSpec(name, "1.0.0", "test", inputs, output, at, **base)


def test_every_builtin_method_is_qualified_or_typed_not_available():
    reg = default_registry()
    states = reg.qualify_all()
    assert len(states) >= 50
    for name, state in states.items():
        spec = reg._specs[name]
        if spec.optional_dependency:
            assert state in ("QUALIFIED", T.NOT_AVAILABLE)
        else:
            assert state == "QUALIFIED", (name, reg._state[name])


def test_describe_lists_types_versions_and_stable_digests():
    first = default_registry().describe()
    json.dumps(first, allow_nan=False)
    assert first["execution_authority"] is False
    fresh = Registry()
    for spec in _declared():
        fresh.declare(spec)
    second = fresh.describe()
    a = {m["name"]: m["qualification_digest"] for m in first["methods"]}
    b = {m["name"]: m["qualification_digest"] for m in second["methods"]}
    assert a == b
    for m in first["methods"]:
        assert m["version"] and m["family"] and m["inputs"] and m["output"]["type"] in T.ALL_TYPES
        assert m["status"] in ("QUALIFIED", T.NOT_AVAILABLE)
        if m["status"] == "QUALIFIED":
            assert len(m["qualification_digest"]) == 64 and "causality" in m["qualification"]["checks"]
    assert {"linear", "rank_threshold", "logistic", "isotonic"} <= {m["name"] for m in first["mappings"]}


def test_chain_type_checks():
    reg = default_registry()
    plan = reg.plan(["vol.ewma", "vol.target_scale"], SRC)
    assert (plan.output_type, plan.output_unit) == (T.SCALAR_FEATURE, "ratio")
    assert plan.steps[0].sources == (T.RETURN_SERIES,) and plan.steps[1].sources == (None,)
    with pytest.raises(ValueError, match="CHAIN_UNBOUND_INPUT"):
        reg.plan(["vol.target_scale"], SRC)          # needs a volatility feature, not a source
    with pytest.raises(ValueError, match="CHAIN_TYPE_MISMATCH"):
        reg.plan(["ts.ar_coef", "vol.target_scale"], SRC)   # ratio -> bps port
    with pytest.raises(ValueError, match="CHAIN_TYPE_MISMATCH"):
        reg.plan(["regime.vol_trend_label", "ts.ar_coef"], SRC)   # label -> numeric
    with pytest.raises(ValueError, match="CHAIN_UNBOUND_INPUT"):
        reg.plan(["cross.spread"], SRC)               # no peer series
    with_pair = dict(SRC, MultiSeries="price")
    assert reg.plan(["cross.spread", "cross.spread_z"], with_pair).output_unit == "zscore"
    assert reg.plan(["regime.vol_trend_label", "regime.conditional_mean"], SRC).output_unit == "bps"
    with pytest.raises(ValueError, match="UNKNOWN_METHOD"):
        reg.plan(["os.system"], SRC)
    with pytest.raises(ValueError, match="METHOD_PARAM"):
        reg.plan([{"method": "vol.ewma", "params": {"lam": 2.0}}], SRC)
    with pytest.raises(ValueError, match="METHOD_PARAMS"):
        reg.plan([{"method": "vol.ewma", "params": {"code": 1}}], SRC)


def test_availability_lag_shifts_outputs_and_is_bounded():
    reg = Registry()
    reg.register(simple("t.mean"))
    reg.register(simple("t.mean_late", lag_bars=3))
    xs = ar1(64, 0.3, seed=1)
    sources = {T.RETURN_SERIES: xs}
    plan = reg.plan(["t.mean_late", "t.mean"], {T.RETURN_SERIES: "bps"})
    assert plan.total_lag == 3
    late = evaluate_plan(reg.get, reg.plan(["t.mean_late"], {T.RETURN_SERIES: "bps"}), sources)
    now = evaluate_plan(reg.get, reg.plan(["t.mean"], {T.RETURN_SERIES: "bps"}), sources)
    assert late[3:] == now[:-3] and late[:3] == [None] * 3
    with pytest.raises(ValueError, match="CHAIN_AVAILABILITY_LAG"):
        reg.plan(["t.mean_late", "t.mean"], {T.RETURN_SERIES: "bps"}, max_lag=2)


def test_lookahead_lag_and_bad_declarations_are_refused():
    reg = Registry()
    with pytest.raises(QualificationError, match="static"):
        reg.register(simple("t.future", lag_bars=-1))
    with pytest.raises(QualificationError, match="static"):
        reg.register(simple("Bad Name"))
    with pytest.raises(QualificationError, match="static"):
        reg.register(simple("t.label", output=Output(T.SCALAR_FEATURE, "label")))
    with pytest.raises(ValueError, match="DUPLICATE_METHOD"):
        reg.declare(simple("t.future"))


def _leaky_series(inputs, p):
    xs = inputs[0]
    out = []
    for i in range(len(xs)):
        nxt = xs[i + 1] if i + 1 < len(xs) else xs[i]
        out.append(None if nxt is None else float(nxt))
    return out


def test_qualification_refuses_a_leaky_series_path():
    reg = Registry()
    leaky = simple("t.leaky", at=lambda inputs, p: inputs[0][-1], series=_leaky_series)
    with pytest.raises(QualificationError, match="causality"):
        reg.register(leaky)
    with pytest.raises(QualificationError):
        reg.get("t.leaky")    # refused for every later use as well
    assert reg.status("t.leaky") == "REFUSED"


def test_qualification_refuses_hidden_future_state():
    cache = {}

    def at(inputs, p):   # remembers the longest input it has seen: a future leak
        xs = inputs[0]
        if len(xs) > len(cache.get("x", [])):
            cache["x"] = list(xs)
        full = cache["x"]
        return None if full[-1] is None else float(full[-1])
    with pytest.raises(QualificationError, match="causality"):
        qualify(simple("t.stateful", at=at, lookback=None))


def test_qualification_refuses_wrong_types_crashes_nondeterminism():
    with pytest.raises(QualificationError, match="types"):
        qualify(simple("t.nan", at=lambda i, p: float("nan")))
    with pytest.raises(QualificationError, match="types"):
        qualify(simple("t.str", at=lambda i, p: "up"))
    with pytest.raises(QualificationError, match="types"):
        qualify(simple("t.range", at=lambda i, p: -1.0, output=Output(T.SCALAR_FEATURE, "bps", lo=0)))
    with pytest.raises(QualificationError, match="crash"):
        qualify(simple("t.short", at=lambda i, p: i[0][-1] + i[0][-2] + 0.0))
    rng = random.Random(5)
    with pytest.raises(QualificationError, match="determinism|causality"):
        qualify(simple("t.random", at=lambda i, p: rng.random()))
    with pytest.raises(QualificationError, match="produces"):
        qualify(simple("t.never", at=lambda i, p: None))
    with pytest.raises(QualificationError, match="runtime"):
        qualify(simple("t.slow", max_seconds=0.0))


def test_optional_dependency_missing_is_typed_not_available():
    reg = Registry()
    reg.declare(simple("t.needs", optional_dependency="surely_missing_package_xyz"))
    with pytest.raises(NotAvailable, match=T.NOT_AVAILABLE):
        reg.get("t.needs")
    assert reg.status("t.needs") == T.NOT_AVAILABLE


def test_enumeration_count_matches_a_hand_count():
    reg = Registry()
    reg.register(simple("t.a"))                                      # bps source -> bps
    reg.register(simple("t.b", output=Output(T.SCALAR_FEATURE, "ratio")))   # bps -> ratio
    ratio_in = port("x", T.SCALAR_FEATURE, units={"ratio"})
    reg.register(simple("t.c", inputs=(ratio_in,), output=Output(T.SCALAR_FEATURE, "bps")))  # ratio -> bps
    src = {T.RETURN_SERIES: "bps"}
    # depth 1: a, b. depth 2: a>b (a>a repeats), b>c. depth 3: a>b>c, b>c>a.
    assert reg.enumerate_chains(src, 1)["count"] == 2
    assert reg.enumerate_chains(src, 2)["count"] == 4
    out = reg.enumerate_chains(src, 3, budget=2)
    assert out["count"] == 6 and out["returned"] == 2 and not out["count_is_lower_bound"]
    full = reg.enumerate_chains(src, 3, budget=100)["chains"]
    assert sorted(map(tuple, full)) == sorted([("t.a",), ("t.b",), ("t.a", "t.b"), ("t.b", "t.c"),
                                               ("t.a", "t.b", "t.c"), ("t.b", "t.c", "t.a")])
    for chain in full:
        reg.plan(chain, src)    # every enumerated chain type-checks
    assert reg.enumerate_chains(src, 3, max_nodes=2)["count_is_lower_bound"] is True


def test_default_enumeration_is_counted_and_every_chain_plans():
    reg = default_registry()
    src = dict(SRC, MultiSeries="price")
    one = reg.enumerate_chains(src, 1, budget=10_000)
    two = reg.enumerate_chains(src, 2, budget=10_000)
    assert one["count"] == one["returned"] > 40
    assert two["count"] > one["count"]
    for chain in two["chains"][::7]:
        plan = reg.plan(chain, src)
        assert plan.output_type == T.SCALAR_FEATURE and plan.output_unit != "label"
    families = reg.enumerate_chains(src, 2, budget=0, families=["volatility"])
    assert families["returned"] == 0 and families["count"] >= 4


def test_a_busy_machine_does_not_disqualify_a_method(monkeypatch):
    """The clock on the wall runs on while other programs compute; methods vanished at random then."""
    from math_research_methods import qualification
    clock = iter(range(0, 10**6, 100))
    monkeypatch.setattr(qualification.time, "monotonic", lambda: float(next(clock)))
    assert qualify(simple("t.starved", max_seconds=5.0)).digest

    def costly(inputs, params):
        sum(math.sin(k) for k in range(20_000))
        return _mean_at(inputs, params)
    with pytest.raises(QualificationError, match="runtime"):
        qualify(simple("t.costly", at=costly, max_seconds=.05))
