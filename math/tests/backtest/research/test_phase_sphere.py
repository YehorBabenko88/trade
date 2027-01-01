import math

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("numba")

from math_backtest.research import candle_pi as cp
from math_backtest.research import level_gravity as lg
from math_backtest.research import phase_sphere as ps

MIN = 60_000


def market(n=40 * 1440, seed=0, vol=1e-3):
    rng = np.random.default_rng(seed)
    t = np.arange(n, dtype="i8") * MIN + 1_700_006_400_000 // 86_400_000 * 86_400_000
    r = rng.standard_normal(n) * vol * np.exp(.5 * np.sin(np.arange(n) / 3000))
    c = 100 * np.exp(np.cumsum(r))
    o = np.r_[100.0, c[:-1]]
    h = np.maximum(o, c) * (1 + np.abs(rng.standard_normal(n)) * vol / 3)
    l = np.minimum(o, c) * (1 - np.abs(rng.standard_normal(n)) * vol / 3)
    v = np.exp(rng.standard_normal(n) * .3) * 10
    buy = v * rng.uniform(.3, .7, n)
    return {"t": t, "o": o, "h": h, "l": l, "c": c, "v": v, "buy": buy, "sell": v - buy, "poc": c,
            "funding": np.full(n, np.nan), "oi": np.cumsum(rng.uniform(-1, 1.2, n)) + 1e4}


def sphere_of(m):
    X, z, sig = ps.state(m["t"], m["c"], m["buy"], m["sell"], m["v"])
    sp = ps.sphere(m["t"], X)
    return X, z, sig, sp, ps.cloud(sp, X)


def test_measures_and_explosions_do_not_see_the_future():
    m = market()
    cut = 30 * 1440 + 123
    X, z, sig, sp, cl = sphere_of(m)
    rows, side, _ = ps.explosions(m["t"], cl)
    g = {k: v.copy() for k, v in m.items()}
    rng = np.random.default_rng(9)
    g["c"][cut + 1:] *= np.exp(np.cumsum(rng.standard_normal(len(g["c"]) - cut - 1)) * 5e-3)
    g["v"][cut + 1:] *= 7
    g["buy"][cut + 1:] = g["v"][cut + 1:]
    g["sell"][cut + 1:] = 0
    X2, z2, sig2, sp2, cl2 = sphere_of(g)
    np.testing.assert_array_equal(X[:cut + 1], X2[:cut + 1])
    np.testing.assert_array_equal(sig[:cut + 1], sig2[:cut + 1])
    for k in ("u", "rho", "resultant", "kappa", "energy", "radial_velocity", "spark_kappa"):
        np.testing.assert_array_equal(cl[k][:cut + 1], cl2[k][:cut + 1], err_msg=k)
    rows2, side2, _ = ps.explosions(m["t"], cl2)
    np.testing.assert_array_equal(rows[rows <= cut], rows2[rows2 <= cut])
    np.testing.assert_array_equal(side[rows <= cut], side2[rows2 <= cut])
    assert len(rows) > 5


def test_mirror_is_an_involution_and_turns_a_burst_up_into_a_burst_down():
    rng = np.random.default_rng(1)
    r = rng.standard_normal((7, 50))
    np.testing.assert_array_equal(ps.mirror(ps.mirror(r)), r)
    up = np.r_[np.zeros(45), np.full(5, 3.0)]                  # a path that ends in a burst up
    assert ps.mirror(up)[:5].sum() == -15.0 and ps.mirror(up)[5:].sum() == 0
    m = market(3 * 1440)
    for f in (ps.mirror_market, ps.time_market, ps.flip_market):
        back = f(f(m))
        for k in ("o", "h", "l", "c", "buy", "sell"):
            np.testing.assert_allclose(back[k], m[k], rtol=1e-12)
    tm = ps.time_market(m)
    np.testing.assert_allclose(np.diff(np.log(tm["c"])), ps.mirror_t(np.diff(np.log(m["o"]))), atol=1e-12)
    mm = ps.mirror_market(m)
    # the returns of the mirrored chart are M of the original returns (open-to-open of the original)
    o = np.log(m["o"])
    c_m = np.log(mm["c"])
    np.testing.assert_allclose(np.diff(c_m), ps.mirror(np.diff(o)), atol=1e-12)
    assert (mm["h"] >= mm["l"]).all()


def test_mirrored_explosion_changes_side():
    m = market(40 * 1440, seed=3)
    n = len(m["c"])
    c = m["c"].copy()
    at = 35 * 1440
    c[at - 4:at + 1] *= np.exp(np.cumsum(np.full(5, .01)))[:, None].ravel()
    c[at + 1:] *= c[at] / m["c"][at]
    m["c"] = c
    m["o"] = np.r_[c[0], c[:-1]]
    m["h"], m["l"] = np.maximum(m["o"], c), np.minimum(m["o"], c)
    X, z, sig, sp, cl = sphere_of(m)
    assert np.sign(X[at, 1]) == 1
    mm = ps.mirror_market(m)
    Xm, *_ = ps.state(mm["t"], mm["c"], mm["buy"], mm["sell"], mm["v"])
    j = n + 3 - at                # backwards the burst ends here: close = the original close before it
    assert Xm[j, 1] < 0


def test_templates_use_only_events_strictly_before():
    rng = np.random.default_rng(2)
    rows = np.sort(rng.choice(np.arange(500, 100_000), 80, replace=False))
    side = rng.choice([-1, 1], 80)
    k = 30
    P, Q = rng.standard_normal((80, k)), rng.standard_normal((80, k))
    f, used = ps.predictors(rows, side, P, Q, k, least=1)
    for i in range(80):
        same = (rows + k < rows[i]) & (side == side[i])
        other = (rows + k < rows[i]) & (side == -side[i])
        assert used[i, 0] == same.sum() and used[i, 1] == other.sum()
        if same.any():
            np.testing.assert_allclose(f["naive"][i], P[same].mean(0))
        if other.any():
            np.testing.assert_allclose(f["m_mirror"][i], Q[other].mean(0))
            np.testing.assert_allclose(f["p_mirror"][i], -P[other].mean(0))
    # changing a later event's paths never changes an earlier forecast
    P2, Q2 = P.copy(), Q.copy()
    P2[40:], Q2[40:] = 99.0, -99.0
    f2, _ = ps.predictors(rows, side, P2, Q2, k, least=1)
    for name in ("naive", "m_mirror", "p_mirror"):
        np.testing.assert_array_equal(f[name][:41], f2[name][:41])
    Y = rng.standard_normal((80, 6))
    a = ps.analogue(rows, side, Y, P, Q, k, least=1)
    a2 = ps.analogue(rows, side, Y, P2, Q2, k, least=1)
    assert np.isfinite(a).any()
    np.testing.assert_array_equal(a[:41], a2[:41])


def test_symmetric_series_show_no_asymmetry():
    rng = np.random.default_rng(4)
    fit = {"omega": 1e-7 * (1 - .95), "alpha": .08, "beta": .87, "nu": 5.0, "var": 1e-7}
    r = ps.garch_surrogate(fit, 300_000, seed=5)
    sig = ps.sigma_before(r)
    z = ps.clip_z(r / sig)
    for k in (1, 5):
        s = ps.symmetry_summands(z, k)
        for name in ("TR", "S", "gamma", "gamma_prime"):
            res = ps.mean_test(s[name], runs=200)
            assert res["ci"][0] <= 0 <= res["ci"][1] or res["p"] > .01, (k, name, res)
    iid = rng.standard_normal(200_000)
    res = ps.mean_test(ps.zumbach_summand(iid))
    assert res["p"] > .01


def test_built_in_asymmetry_is_found_and_the_mirror_forecast_beats_the_naive_one():
    # slow build-up, fast crash: down explosions are common; up explosions are their M-images and rare.
    rng = np.random.default_rng(6)
    k = 40
    build = np.linspace(0.2, 1.0, k)          # path before a crash rises slowly ...
    crash = -np.full(3, 8.0)
    pieces, rows, side = [], [], []
    pos = 0
    for j in range(1200):
        up = rng.random() < .1
        noise = rng.standard_normal(200)
        if up:                                 # M-image: a jump up, then a slow decline
            seg = np.r_[noise[:100], -crash[::-1], -build[::-1] + rng.standard_normal(k) * .3, noise[100:157]]
            at = pos + 100 + 3 - 1
        else:
            seg = np.r_[noise[:100], build + rng.standard_normal(k) * .3, crash, noise[100:157]]
            at = pos + 100 + k + 3 - 1
        pieces.append(seg)
        rows.append(at)
        side.append(1 if up else -1)
        pos += len(seg)
    r = np.concatenate(pieces)
    z = r / r.std()
    found = [ps.mean_test(ps.symmetry_summands(z, 1)[n], runs=100)["p"] for n in ("TR", "gamma")]
    assert min(found) < 1e-3
    p = np.r_[0.0, np.cumsum(r)]
    rows, side = np.array(rows) + 1, np.array(side)
    sig = np.ones(len(p))
    P, Q = ps.paths(p, sig, rows, k, gap=3)
    f, _ = ps.predictors(rows, side, P, Q, k, least=3)
    up = side > 0
    se_m, _ = ps.losses(P[up], f["m_mirror"][up])
    se_n, _ = ps.losses(P[up], f["naive"][up])
    se_0, _ = ps.losses(P[up], f["zero"][up])
    ok = np.isfinite(se_m) & np.isfinite(se_n)
    assert ok.sum() > 50
    assert se_m[ok].mean() < se_n[ok].mean() < se_0[ok].mean()
    dm, pval, _ = ps.diebold_mariano(se_n[ok], se_m[ok])
    assert dm > 0


def test_null_models_are_symmetric_and_keep_what_they_should():
    rng = np.random.default_rng(7)
    r = rng.standard_t(4, 50_000) * np.repeat(np.exp(rng.standard_normal(500)), 100)
    s = ps.iaaft(r, seed=1)
    np.testing.assert_allclose(np.sort(s), np.sort(r))
    b = ps.block_flip(r, 100, seed=1, reverse=True)
    assert len(b) == len(r) and abs(np.abs(b).sum() - np.abs(r).sum()) < 1e-6 * np.abs(r).sum()
    fit = ps.fit_garch(r)
    assert 0 < fit["alpha"] + fit["beta"] < 1


def test_benjamini_yekutieli_is_stricter_than_bh_and_pbo_and_mde():
    p = np.array([.001, .01, .02, .04, .2])
    by = ps.benjamini_yekutieli(p)
    assert (by >= p).all() and by[0] == pytest.approx(.001 * 5 * sum(1 / i for i in range(1, 6)))
    rng = np.random.default_rng(8)
    pbo, n = ps.pbo_cscv(rng.standard_normal((20, 400)))
    assert n == 70 and .2 < pbo < .8
    assert ps.mde(1.0, 100) == pytest.approx((1.6448536 + .8416212) / 10, rel=1e-4)


def test_level_gravity_hits_match_a_random_walk_for_massless_levels():
    m = market(60 * 1440, seed=11)
    r = ps.returns(m["t"], m["c"])
    scale = ps.sigma_before(r)
    levels = lg.profile_levels(m["t"], m["poc"], m["v"], m["c"], m["oi"], m["buy"] - m["sell"])
    assert len(levels[0]) and (levels[0] % 86_400_000 == 0).all()
    s = lg.samples(m["t"], m["o"], m["h"], m["l"], m["c"], scale, levels, K=60)
    near = s["r"] < 1
    assert near.sum() > 100
    assert abs(s["hit"][near].mean() - s["hit_mirror"][near].mean()) < .1
    assert lg.branching_ratio(np.random.default_rng(0).poisson(3, 1000)) < .1
    assert lg.branching_ratio(np.random.default_rng(0).negative_binomial(1, .25, 1000)) > .3


def test_candle_projection_red_candles_are_vertical_and_nulls_keep_marginals():
    m = market(5 * 1440, seed=12)
    r = ps.returns(m["t"], m["c"])
    sig = ps.sigma_before(r)
    dx, dy, colour = cp.steps(m["t"], m["o"], m["c"], m["v"], m["buy"], sig, "unit")
    th = np.arctan2(dy, dx)
    red = (colour < 0) & np.isfinite(th) & (dy != 0)
    np.testing.assert_allclose(np.abs(th[red]), math.pi / 2)
    green = (colour > 0) & np.isfinite(dx)
    assert (dx[green] == -1).all()
    ws = cp.window_stats(dx, dy, 60)
    assert set(cp.STATS) <= set(ws) and len(ws["sinuosity"]) > 50
    rng = np.random.default_rng(0)
    for kind in ("N1", "N2", "N3", "N4"):
        x, y = cp.null_steps(dx, dy, colour, kind, rng)
        assert len(x) == len(y) > 1000
    f = cp.rolling(dx, dy, 60)
    g = cp.rolling(np.r_[dx[:3000], dx[3000:] * 0 - 5], np.r_[dy[:3000], dy[3000:] + 9], 60)
    np.testing.assert_array_equal(np.nan_to_num(f["sinuosity"][:3000]), np.nan_to_num(g["sinuosity"][:3000]))
