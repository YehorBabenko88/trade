"""Known geometric objects and causal numerical hypotheses, not trading claims."""
import math

import numpy as np
import pytest

pytest.importorskip("numba")
from strategy_audit import hypothesis_language as hl, hypothesis_spaces as hs  # noqa: E402


def function(name):
    candidate = getattr(hs, name, None)
    assert callable(candidate), f"missing geometry adapter: {name}"
    return candidate


def test_pi_is_a_total_turn_not_a_mean_angle_and_zero_steps_do_not_turn():
    turn = function("turn_geometry")
    steps = np.array([[1., 0.], [0., 0.], [0., 1.], [-1., 0.]])
    assert turn(steps) == pytest.approx([1., 0., .25, .25, 0.])
    assert turn(steps * 7) == pytest.approx(turn(steps))
    assert turn(np.array([[1., 0.], [1., 0.]])) == pytest.approx([0., 1., .75, 1.25, 1.])
    assert np.isnan(turn(np.zeros((4, 2)))).all()


def test_the_constants_are_told_apart_on_windows_like_those_of_a_market():
    """Each distance is a question of its own: on real windows the first version gave pi and its controls one and the same order."""
    rng = np.random.default_rng(5)
    got = np.array([hs.read(rng.standard_t(4, (96, 9))) for _ in range(1500)])
    names = [f"{s}.{o}" for s, o, _ in hs.outputs()][:hs.COUNT]

    def like(a, b):
        x, y = got[:, names.index(a)], got[:, names.index(b)]
        ok = np.isfinite(x) & np.isfinite(y)
        assert ok.sum() > 300
        r = [np.argsort(np.argsort(v[ok])) for v in (x, y)]
        return abs(np.corrcoef(*r)[0, 1])
    turned = got[:, names.index("TURNPI.total")]
    assert np.nanmin(turned) < .5 and np.nanmax(turned) > 1.5 and np.nanmax(turned) <= 2
    assert like("TURNPI.total", "CURVE.turning") < .6
    for a, b in (("near_pi", "near_three_quarters_pi"), ("near_pi", "near_five_quarters_pi"), ("near_three_quarters_pi", "near_five_quarters_pi"), ("total", "near_pi"),
                 ("total", "near_three_quarters_pi"), ("total", "near_five_quarters_pi")):
        assert like(f"TURNPI.{a}", f"TURNPI.{b}") < .95
    assert like("FIBONACCI.price_distance", "FIBONACCI.price_placebo") < .9
    beyond = got[:, names.index("FIBONACCI.price_ratio")] > 1
    assert beyond.any() and np.isnan(got[beyond][:, names.index("FIBONACCI.price_distance")]).all()


def test_log_tortuosity_of_straight_bent_and_closed_paths():
    tort = function("log_tortuosity")
    assert tort(np.array([[1., 0.], [1., 0.]])) == pytest.approx(0.)
    assert tort(np.array([[1., 0.], [0., 1.], [-1., 0.]])) == pytest.approx(math.log(3))
    loop = np.array([[1., 0.], [-1., 0.]])
    assert tort(loop) == pytest.approx(math.log(1e6))
    assert tort(loop * 13) == pytest.approx(tort(loop))
    assert np.isnan(tort(np.zeros((4, 2))))


def test_confirmed_swings_give_fibonacci_and_golden_ratios_with_placebos():
    ratios = function("swing_ratios")
    # Low at index 4, high at 14, latest price 3.82: 61.8% of a 10-unit impulse.
    path = np.r_[np.linspace(2, 0, 5), np.linspace(1, 10, 10), np.linspace(9, 3.82, 7)]
    r = ratios(path)
    assert r[0] == pytest.approx(.618)
    assert r[1] == pytest.approx(.7)
    assert r[2] == pytest.approx(0.)
    assert r[3] == pytest.approx(.018)
    assert r[4] > 0 and r[5] == pytest.approx(0.)  # 7 bars: placebo, not Fibonacci
    assert r[6] == pytest.approx(abs(.618 - (math.sqrt(5) - 1) / 2))
    assert r[7] == pytest.approx(.118)
    assert ratios(100 - path * 3) == pytest.approx(r)
    assert np.isnan(ratios(np.arange(97, dtype=float))).all()
    # The prospective last pivot is not usable before two confirming bars.
    assert np.isnan(ratios(path[:16])).all()


def test_finite_scale_graph_dimension_distinguishes_line_and_jagged_path():
    dimension = function("graph_dimension")
    t = np.linspace(0, 1, 97)
    line = dimension(t)
    rng = np.random.default_rng(42)
    noise = rng.normal(size=len(t))
    assert line == pytest.approx(1.)
    assert dimension(noise) > line + .15
    assert dimension(noise * 100 + 50) == pytest.approx(dimension(noise))
    assert dimension(np.ones(97)) == pytest.approx(1.)


def test_takens_uses_historical_nonoverlapping_neighbours():
    takens = function("delay_dynamics")
    # A constant-slope path has a known 4-bar continuation and zero divergence.
    x = np.arange(97, dtype=float)
    out = takens(x)
    assert out[0] == pytest.approx(4.)
    assert out[1] > 0.  # must not choose the current point or overlapping vectors
    assert out[2] == pytest.approx(0., abs=1e-10)
    assert takens(x * 13 + 250) == pytest.approx(out)
    # For p(t)=exp(.04*t), separation of any two delay vectors grows by exp(.04).
    assert takens(np.exp(.04 * x))[2] == pytest.approx(.04, abs=1e-9)
    assert np.isnan(takens(np.ones(97))).all()


def test_shannon_entropy_of_three_equiprobable_symbols():
    entropy = function("shannon_sign_entropy")
    assert entropy(np.ones(96)) == pytest.approx(0.)
    assert entropy(np.tile([-1., 0., 1.], 32)) == pytest.approx(1.)
    assert entropy(np.tile([-1., 1.], 48)) == pytest.approx(math.log(2) / math.log(3))
    assert entropy(np.zeros(96)) == pytest.approx(0.)


def test_new_features_are_registered_in_the_existing_search_language():
    expected = {
        "TURNPI": {"total", "near_pi", "near_three_quarters_pi", "near_five_quarters_pi", "endpoint_near_pi"},
        "TORTUOSITY": {"price"},
        "TORTUOSITY_SPACE": {"space"},
        "FIBONACCI": {"price_ratio", "time_ratio", "price_distance", "price_placebo", "time_distance", "time_placebo"},
        "GOLDEN": {"distance", "placebo"},
        "DIMENSION": {"box_graph"},
        "TAKENS": {"analog_move", "neighbor_distance"},
        "LYAPUNOV": {"finite_time"},
        "SHANNON": {"sign_entropy"},
        "FRACTAL": {"hurst"},
    }
    names = hs.outputs()
    for field, outputs in expected.items():
        for output in outputs:
            assert (field, output) in {(s, o) for s, o, _ in names}
            for scale in (5, 60, 240):
                w = f"{field}.{output}@{scale}"
                assert hl.read(hl.write(w)) == w
                assert "окно" in hl.words(w)
    values = hs.read(np.random.default_rng(42).normal(size=(96, 9)))
    assert len(values) == hs.COUNT
    assert not np.isinf(values).any()
    assert len(names) == hs.COUNT + 18


def test_translation_uses_actual_completed_closes_and_refuses_gapped_path():
    # Normalized movement channel is monotonically positive; the actual
    # completed closes have a 61.8% correction. The close at the decision
    # minute and later closes must be invisible.
    path = np.r_[np.linspace(2, 0, 5), np.linspace(1, 10, 10), np.linspace(9, 3.82, 7)]
    closes = np.r_[np.linspace(3, 2.1, 97 - len(path)), path] + 100
    closes = np.r_[closes, [200., 300.]]
    rows = np.ones((len(closes), 9))
    times = np.arange(len(closes), dtype="i8") * 60_000
    fill = np.array([97], dtype="i8")
    names = hs.outputs()
    needs = np.zeros((len(names), 9), dtype=bool)
    for j, (_, _, columns) in enumerate(names):
        needs[j, list(columns)] = True
    column = [s + "." + o for s, o, _ in names].index("FIBONACCI.price_ratio")

    def translate(price, stamps):
        out = np.empty((1, len(names)))
        hs.translate(rows, fill, 1, needs, hs.COUNT, out, price, stamps)
        return out

    exact = translate(closes, times)
    assert exact[0, column] == pytest.approx(.618)
    altered = closes.copy()
    altered[97:] *= 100
    assert np.array_equal(exact, translate(altered, times), equal_nan=True)
    gap = times.copy()
    gap[40:] += 60_000
    assert np.isnan(translate(closes, gap)[0, column])


def test_perfectly_repeated_delay_vector_is_a_valid_analog():
    # A periodic four-step path: exact historical repetitions are the best
    # analogue, even though zero separation cannot estimate divergence.
    path = np.tile([0., 1., 0., -1.], 25)[:97]
    out = function("delay_dynamics")(path)
    assert out[0] == pytest.approx(0.)
    assert out[1] == pytest.approx(0.)
