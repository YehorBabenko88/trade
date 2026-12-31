"""The measured liquid: holes are no movement, nothing is known early, a planted law is found and measured."""
import numpy as np
import pytest

pytest.importorskip("numba")
from strategy_audit import evaluate, fluid as f  # noqa: E402

START = evaluate.ms("2023-01-18")


def made(days=30, seed=0):
    g = np.random.default_rng(seed)
    n = days * f.PER_DAY
    flow = g.normal(0, 5, n)
    move = 1e-4 * np.sign(flow) * np.sqrt(np.abs(flow)) + g.normal(0, 1e-5, n)
    mid = 30_000 * np.exp(np.cumsum(move))
    x = np.stack([mid, mid + .1, mid - .1, flow, np.abs(flow) + 5, g.normal(0, .2, n), g.normal(0, .1, n), np.full(n, 50.0) + g.normal(0, 5, n), np.ones(n)])
    hole = g.integers(9000, n, 40)
    x[:, hole] = 0
    return x


def test_a_hole_in_the_book_is_no_movement():
    c = f.Cells(made(), START)
    assert (~c.ok).any() and np.abs(np.diff(c.logp)).max() < .01
    unit = f.inputs(c)[2]
    assert np.nanmax(unit[f.PER_DAY:]) < 1e-3


def test_the_square_root_law_that_was_planted_is_measured():
    p = f.physics(f.Cells(made(60), START), evaluate.ms("2026-01-01"))
    assert p["impact_exponent"]["10s"] == pytest.approx(.5, abs=.06) and p["darcy_r2"]["10s"]["root"] > .9
    assert abs(p["after_the_push"]["10s"][1]) < 4


def test_the_inputs_do_not_know_the_next_rows():
    x = made()
    cut = 20 * f.PER_DAY
    y = x.copy()
    y[:, cut:] = made(seed=1)[:, cut:] * 1.5
    a, b = (f.inputs(f.Cells(v, START)) for v in (x, y))
    assert np.array_equal(a[1][:cut], b[1][:cut]) and not np.array_equal(a[1][cut:], b[1][cut:])
