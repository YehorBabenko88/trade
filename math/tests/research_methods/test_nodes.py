"""Known-answer, causality and edge-case checks for every research node."""
import math
import random

import pytest

from math_research_methods import default_registry
from math_research_methods import typesys as T
from math_research_methods.engine import run_method
from math_research_methods.nodes.cross import critical_values, engle_granger
from math_research_methods.nodes.microstructure import order_flow_imbalance
from math_research_methods.nodes.regimes import binary_segmentation, prefix_changepoints
from math_research_methods.nodes.volatility import fit_garch11
from math_research_methods.qualification import QualificationError, qualify
from math_research_methods.spec import MethodSpec, Output, Param
from math_research_methods.nodes.regimes import X as REGIME_PORT

from .helpers import ar1, method_at, method_series, walk

ALL = default_registry().names()


@pytest.mark.parametrize("name", ALL)
def test_each_node_is_causal_and_survives_edge_cases(name):
    """Independent of the gate: perturb the future, insert gaps, flatten and
    shorten inputs of every node on fresh random data."""
    reg = default_registry()
    if reg.status(name) == T.NOT_AVAILABLE:
        pytest.skip("optional dependency missing")
    spec = reg.get(name)
    params = spec.resolve()
    from math_research_methods import synthetic
    n = max(200, spec.warmup_bars(params) + 60)
    base = synthetic.port_inputs(spec, n, seed=4242)
    t = n - 25
    idx = list(range(t - 6, n))
    ref = run_method(spec, base, params, idx)
    future = synthetic.port_inputs(spec, n, seed=777)
    changed = run_method(spec, [x[:t + 1] + y[t + 1:] for x, y in zip(base, future)], params, idx)
    assert [ref[i] for i in idx if i <= t] == [changed[i] for i in idx if i <= t]
    assert any(ref[i] is not None for i in idx)
    for case in ("flat", "gaps", "short"):
        if case == "flat":
            inputs = synthetic.port_inputs(spec, n, seed=1, kind="flat")
        elif case == "gaps":
            inputs = [list(x) for x in base]
            for x in inputs:
                for i in range(0, n, 17):
                    x[i] = None
        else:
            inputs = [x[:3] for x in base]
        for v in run_method(spec, inputs, params):
            assert spec.output.honours(v), (case, v)


# -- time series -----------------------------------------------------------------
def test_ar1_coefficient_is_recovered():
    xs = ar1(3000, 0.6, seed=3)
    assert abs(method_at("ts.ar_coef", [xs], window=512) - 0.6) < 0.08
    assert abs(method_at("ts.pacf", [xs], window=512, lag=2)) < 0.1
    assert abs(method_at("ts.pacf", [xs], window=512, lag=1) - 0.6) < 0.08
    neg = ar1(3000, -0.4, seed=4)
    assert abs(method_at("ts.ar_coef", [neg], window=512) + 0.4) < 0.08


def test_ar_forecast_and_baselines():
    xs = ar1(600, 0.6, seed=9)
    f = method_at("ts.ar_forecast", [xs], window=512, order=1)
    m = sum(xs[-512:]) / 512
    assert f == pytest.approx(m + 0.6 * (xs[-1] - m), abs=0.1 * abs(xs[-1] - m) + 0.05)
    assert method_at("ts.forecast_persistence", [xs]) == xs[-1]
    assert method_at("ts.forecast_mean", [xs], window=16) == pytest.approx(sum(xs[-16:]) / 16)
    prices = [100 * math.exp(0.0003 * i) for i in range(100)]
    assert method_at("ts.trend_slope", [prices], window=32) == pytest.approx(3.0, rel=1e-6)
    assert method_at("ts.forecast_drift", [prices], window=32) == pytest.approx(3.0, rel=1e-6)


# -- volatility --------------------------------------------------------------------
def test_ewma_parkinson_garman_klass_known_values():
    xs = [10.0, -10.0] * 100
    assert method_at("vol.ewma", [xs], window=128) == pytest.approx(10.0)
    rows = [(100.0, 100.0 * math.exp(0.01), 100.0, 100.0)] * 40
    expected = math.sqrt(0.01 ** 2 / (4 * math.log(2))) * 1e4
    assert method_at("vol.parkinson", [rows], window=32) == pytest.approx(expected)
    gk = math.sqrt(0.5 * 0.01 ** 2) * 1e4
    assert method_at("vol.garman_klass", [rows], window=32) == pytest.approx(gk)
    assert method_at("vol.target_scale", [[20.0]], target_bps=10.0) == pytest.approx(0.5)
    assert method_at("vol.target_scale", [[0.1]], target_bps=10.0, max_scale=3.0) == 3.0


def simulate_garch(n, omega, alpha, beta, seed=1):
    rng = random.Random(seed)
    h = omega / (1 - alpha - beta)
    out = []
    for _ in range(n):
        x = math.sqrt(h) * rng.gauss(0, 1)
        out.append(x)
        h = omega + alpha * x * x + beta * h
    return out


def test_garch_parameters_are_roughly_recovered():
    xs = simulate_garch(4000, 2.0, 0.1, 0.85, seed=11)
    omega, alpha, beta, _ = fit_garch11(xs, max_evals=800)
    assert abs(alpha - 0.1) < 0.05 and abs(beta - 0.85) < 0.08
    assert abs(alpha + beta - 0.95) < 0.04


def test_garch_series_is_a_volatility_forecast_and_causal():
    xs = simulate_garch(700, 2.0, 0.1, 0.85, seed=2)
    out = method_series("vol.garch11", [xs], window=256, refit_every=32)
    assert all(v is None for v in out[:255]) and all(v is not None and v > 0 for v in out[255:])
    prefix = method_series("vol.garch11", [xs[:500]], window=256, refit_every=32)
    assert prefix == out[:500]


# -- regimes -------------------------------------------------------------------------
def shifted(n=400, at=200, size=3.0, seed=5):
    rng = random.Random(seed)
    return [rng.gauss(size if i >= at else 0.0, 1.0) for i in range(n)]


def test_bocpd_detects_a_planted_mean_shift_only_after_it_happens():
    xs = shifted()
    p = method_series("regime.bocpd", [xs], hazard_bars=100, recent=5)
    assert max(v for v in p[33:200] if v is not None) < 0.5
    assert max(p[200:215]) > 0.5
    # Causal: the same values when the series stops before the shift.
    assert method_series("regime.bocpd", [xs[:200]], hazard_bars=100, recent=5) == p[:200]


def test_cusum_turns_positive_after_an_upward_shift():
    xs = shifted(at=300, size=1.5)
    before = method_at("regime.cusum", [xs[:300]], window=128)
    after = method_at("regime.cusum", [xs[:330]], window=128)
    assert after > before and after > 10


def test_offline_changepoints_never_use_a_boundary_found_with_future_data():
    xs = shifted(n=400, at=250, size=2.5, seed=8)
    params = dict(window=128, refit_every=16, confirm=8, min_size=8, penalty=3.0)
    full = method_series("regime.binseg_prefix", [xs], **params)
    for t in range(127, 400, 7):
        assert method_series("regime.binseg_prefix", [xs[:t + 1]], **params) == full[:t + 1]
    # The offline detector on the whole sample finds ~250; at bars before
    # 250 + confirm that boundary is never the reported one.
    assert any(abs(b - 250) <= 3 for b in binary_segmentation(xs))
    for i in range(127, 250 + 8):
        assert full[i] is None or abs((i - full[i]) - 250) > 3
    later = [i - full[i] for i in range(300, 380) if full[i] is not None]
    assert later and all(abs(b - 250) <= 3 for b in later)


def test_a_leaky_offline_wrapper_is_refused_by_the_gate():
    def leaky_series(inputs, p):
        xs = inputs[0]
        if any(v is None for v in xs) or len(xs) < 32:
            return [None] * len(xs)
        found = binary_segmentation(xs)            # whole sample, future included
        last = lambda i: max([b for b in found if b <= i], default=0)
        return [float(i - last(i)) for i in range(len(xs))]
    spec = MethodSpec("t.leaky_offline", "1.0.0", "regime", (REGIME_PORT,), Output(T.SCALAR_FEATURE, "bars", lo=0),
                      lambda i, p: leaky_series(i, p)[-1] if i[0] else None, lookback=None, series=leaky_series)
    with pytest.raises(QualificationError, match="causality"):
        qualify(spec)


def test_prefix_wrapper_with_ruptures_or_typed_not_available():
    reg = default_registry()
    if reg.status("regime.ruptures_prefix") == T.NOT_AVAILABLE:
        with pytest.raises(ValueError, match=T.NOT_AVAILABLE):
            reg.get("regime.ruptures_prefix")
        return
    xs = shifted(n=400, at=250, size=2.5, seed=8)
    full = method_series("regime.ruptures_prefix", [xs])
    for t in range(127, 400, 13):
        assert method_series("regime.ruptures_prefix", [xs[:t + 1]]) == full[:t + 1]


def test_vol_trend_label_and_conditional_mean():
    rng = random.Random(1)
    xs = [rng.gauss(0.5, 1) for _ in range(300)] + [rng.gauss(0.5, 8) for _ in range(40)]
    assert method_at("regime.vol_trend_label", [xs], window=32, history=256).startswith("volatile")
    assert method_at("regime.vol_trend_label", [xs[:300]], window=32, history=256).startswith("calm")
    labels = ["a" if i % 2 else "b" for i in range(100)]
    rets = [5.0 if i % 2 == 0 else -5.0 for i in range(100)]   # after "a" (odd i) comes an even i: +5
    spec = default_registry().get("regime.conditional_mean")
    labels = [("calm_up" if lab == "a" else "calm_down") for lab in labels]
    value = spec.at([labels, rets], spec.resolve({"window": 64, "min_count": 4}))
    assert value == pytest.approx(5.0)   # the last label (i=99) is "a"


# -- spectral ----------------------------------------------------------------------------
def sine(n, period, amp=1.0, phase=0.0, noise=0.0, seed=0):
    rng = random.Random(seed)
    return [amp * math.sin(2 * math.pi * i / period + phase) + rng.gauss(0, noise) for i in range(n)]


def test_goertzel_and_periodogram_find_a_planted_period():
    xs = sine(200, 16, noise=0.3, seed=2)
    assert method_at("spec.goertzel_power", [xs], window=64, period=16.0) > 0.6
    assert method_at("spec.goertzel_power", [xs], window=64, period=11.0) < 0.2
    assert method_at("spec.periodogram_peak", [xs], window=64) == pytest.approx(16.0)
    assert method_at("spec.welch_peak", [xs], window=64, segment=32) == pytest.approx(16.0)
    pure = sine(64, 16)
    # Linear detrending of a finite window removes a little of the tone's energy.
    assert 0.9 < method_at("spec.goertzel_power", [pure], window=64, period=16.0) <= 1.0


def test_spectral_entropy_and_cycle_component():
    tone = sine(128, 16)
    rng = random.Random(3)
    noise = [rng.gauss(0, 1) for _ in range(128)]
    assert method_at("spec.entropy", [tone], window=64) < 0.3
    assert method_at("spec.entropy", [noise], window=64) > 0.7
    # The fitted cycle at t reproduces the tone's value (in window sds).
    xs = sine(100, 16, amp=2.0)
    sd = math.sqrt(sum(v * v for v in xs[-64:]) / 64 - (sum(xs[-64:]) / 64) ** 2)
    assert method_at("spec.cycle_component", [xs], window=64) == pytest.approx(xs[-1] / sd, abs=0.1)


# -- geometry -------------------------------------------------------------------------------
def test_geometry_invariants_on_known_shapes():
    line = [float(i) for i in range(80)]
    assert method_at("geo.turning", [line], window=32) == pytest.approx(1.0)
    assert method_at("geo.tortuosity", [line], window=32) == pytest.approx(1.0)
    circle = sine(120, 40)   # delay tau = period/4, dim 2 -> a circle
    assert method_at("geo.curvature", [circle], window=40, tau=10, dim=2) == pytest.approx(1.0, abs=0.02)
    det_periodic = method_at("geo.rqa_det", [sine(200, 20)], window=64)
    rng = random.Random(1)
    det_noise = method_at("geo.rqa_det", [[rng.gauss(0, 1) for _ in range(200)]], window=64)
    assert det_periodic > 0.9 and det_noise < det_periodic
    assert 0 < method_at("geo.rqa_rr", [sine(200, 20)], window=64) < 1


def test_surface_residual_flags_a_point_off_the_fitted_surface():
    xs = sine(120, 40, noise=0.01, seed=3)
    on = method_at("geo.surface_residual", [xs], window=60, tau=10, dim=2)
    off = method_at("geo.surface_residual", [xs[:-1] + [3.0]], window=60, tau=10, dim=2)
    assert on is not None and off is not None and off > 10 * max(on, 1e-6)


# -- cross market ----------------------------------------------------------------------------------
def coint_pair(n, seed):
    rng = random.Random(seed)
    x = 0.0
    e = 0.0
    pairs = []
    for _ in range(n):
        x += rng.gauss(0, 0.01)
        e = 0.5 * e + rng.gauss(0, 0.005)
        pairs.append((math.exp(0.3 + 1.5 * x + e), math.exp(x)))
    return pairs


def independent_pair(n, seed):
    a, b = walk(n, seed=seed, vol=0.01), walk(n, seed=seed + 10_000, vol=0.01)
    return list(zip(a, b))


def _reject(pairs):
    own = [math.log(a) for a, _ in pairs]
    peer = [math.log(b) for _, b in pairs]
    return engle_granger(own, peer, lags=1)["cointegrated_5pct"]


def test_cointegration_detected_on_a_constructed_pair_at_nominal_size_otherwise():
    hits = sum(_reject(coint_pair(250, s)) for s in range(60))
    assert hits >= 57
    false = sum(_reject(independent_pair(250, s)) for s in range(300))
    assert false / 300 <= 0.10          # nominal 5%, generous binomial bound
    pair = coint_pair(300, 1)
    out = engle_granger([math.log(a) for a, _ in pair], [math.log(b) for _, b in pair])
    assert out["hedge_ratio"] == pytest.approx(1.5, abs=0.1)
    assert method_at("cross.eg_adf", [pair], window=256) < critical_values(256)["1%"]
    assert critical_values(10 ** 9)["5%"] == pytest.approx(-3.33613, abs=1e-6)


def test_spread_leadlag_and_relative_strength():
    pair = coint_pair(300, 2)
    spread = method_series("cross.spread", [pair], window=128)
    z = method_at("cross.spread_z", [[v for v in spread if v is not None]], window=64)
    assert z is not None and abs(z) < 5
    rng = random.Random(4)
    peer_r = [rng.gauss(0, 10) for _ in range(300)]
    own_r = [0.0] + [0.9 * peer_r[i - 1] + rng.gauss(0, 2) for i in range(1, 300)]
    own, peer, a, b = [], [], 100.0, 50.0
    for x, y in zip(own_r, peer_r):
        a *= math.exp(x / 1e4)
        b *= math.exp(y / 1e4)
        own.append(a)
        peer.append(b)
    pairs = list(zip(own, peer))
    assert method_at("cross.leadlag", [pairs], window=128, lag=1) > 0.8
    assert abs(method_at("cross.leadlag", [pairs], window=128, lag=-1)) < 0.3
    assert method_at("cross.leadlag_best", [pairs], window=128, max_lag=4) == 1.0
    rs = method_at("cross.relative_strength", [pairs], window=32)
    expected = (math.log(own[-1] / own[-33]) - math.log(peer[-1] / peer[-33])) * 1e4
    assert rs == pytest.approx(expected)


# -- microstructure -----------------------------------------------------------------------------------
def book(bid, ask, bs, a_s):
    return {"bid": bid, "ask": ask, "bid_size": bs, "ask_size": a_s}


def test_ofi_sign_on_a_constructed_book():
    up = [book(100.0, 100.2, 5, 5), book(100.1, 100.3, 7, 5)]      # bid steps up with size
    assert order_flow_imbalance(*up) > 0
    assert method_at("micro.ofi", [up], window=1) > 0
    down = [book(100.0, 100.2, 5, 5), book(99.9, 100.1, 5, 6)]     # ask steps down, bid retreats
    assert order_flow_imbalance(*down) < 0
    assert method_at("micro.ofi", [down], window=1) < 0
    # Same prices: bid size +3, ask size -1 -> e = 3 + 1 = 4 (Cont et al.).
    assert order_flow_imbalance(book(1, 2, 2, 4), book(1, 2, 5, 3)) == pytest.approx(4.0)


def test_book_imbalance_microprice_tape_and_kyle_lambda():
    assert method_at("micro.book_imbalance", [[book(100, 101, 3, 1)]]) == pytest.approx(0.5)
    micro = (101 * 3 + 100 * 1) / 4
    assert method_at("micro.microprice_dev", [[book(100, 101, 3, 1)]]) == pytest.approx((micro - 100.5) / 100.5 * 1e4)
    tape = [(3.0, 1.0, 4)] * 16
    assert method_at("micro.trade_sign_imbalance", [tape], window=16) == pytest.approx(0.5)
    rng = random.Random(6)
    tape, rets = [], []
    for _ in range(200):
        buy, sell = rng.random() * 10, rng.random() * 10
        tape.append((buy, sell, 5))
        rets.append(None)
    scale = sum(b + s for b, s, _ in tape[-64:]) / 64
    rets = [2.0 * (b - s) / scale + rng.gauss(0, 0.1) for b, s, _ in tape]
    assert method_at("micro.kyle_lambda", [tape, rets], window=64) == pytest.approx(2.0, abs=0.1)


# -- mappings --------------------------------------------------------------------------------------------
def test_mappings_fit_on_train_and_have_the_right_shape():
    from math_research_methods import mappings
    rng = random.Random(2)
    x = [rng.gauss(0, 1) for _ in range(400)]
    y = [2 * v + rng.gauss(0, 0.5) for v in x]
    lin = mappings.fit_linear(x, y)
    assert mappings.predict(lin, 1.0) > mappings.predict(lin, -1.0)
    rank = mappings.fit_rank_threshold(x, y)
    assert mappings.predict(rank, 3.0) > 0 > mappings.predict(rank, -3.0) and mappings.predict(rank, 0.0) == 0.0
    logit = mappings.fit_logistic(x, y)
    assert mappings.probability_logistic(logit, 2.0) > 0.9 and mappings.predict(logit, -2.0) < 0
    iso = mappings.fit_isotonic(x, y)
    grid = [mappings.predict(iso, v / 10) for v in range(-30, 31)]
    assert grid == sorted(grid)
    neg = mappings.fit_isotonic(x, [-v for v in y])
    grid = [mappings.predict(neg, v / 10) for v in range(-30, 31)]
    assert grid == sorted(grid, reverse=True)
    assert mappings.fit_linear([1.0] * 20, y[:20]) is None
    with pytest.raises(ValueError):
        mappings.get("neural_net")
