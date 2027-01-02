"""The engine of hypotheses: each space keeps its meaning, no word knows the future, a planted law is found, luck is not."""
import math

import numpy as np
import pytest

pytest.importorskip("numba")
from strategy_audit import data, engine, hypothesis_language as hl, hypothesis_spaces as hs, run_hypotheses as rh, run_situations as rs  # noqa: E402
from test_audit_neural import market  # noqa: E402

G = np.random.default_rng(3)


def test_riemannian_distance_does_not_depend_on_units():
    x, y, mix = G.normal(size=(200, 4)), G.normal(size=(200, 4)) * [1, 2, 3, 4], G.normal(size=(4, 4))
    a, b = hs.covariance(x), hs.covariance(y)
    d = lambda p, q: np.linalg.norm(hs.tangent(p, q))                                                      # noqa: E731
    assert d(a, b) == pytest.approx(d(b, a)) and d(a, a) == pytest.approx(0, abs=1e-6)
    assert d(mix @ a @ mix.T, mix @ b @ mix.T) == pytest.approx(d(a, b))
    assert hs.tangent(np.eye(3) * math.e, np.eye(3)) == pytest.approx(np.eye(3))


def test_fisher_rao_of_equal_means_is_the_logarithm_of_the_spreads():
    x = hs.standard(G.normal(size=500))
    assert hs.fisher(x * 3, x) == pytest.approx(math.sqrt(2) * math.log(3), rel=1e-6) or hs.fisher(x * 3, x) == pytest.approx(-math.sqrt(2) * math.log(3), rel=1e-6)
    assert hs.fisher(x + 1, x) == pytest.approx(-hs.fisher(x - 1, x)) and hs.fisher(x + 1, x) > 0


def test_levy_area_of_a_circle_and_its_sign():
    a = np.linspace(0, 2 * math.pi, 2001)
    dx, dy = np.diff(np.cos(a)), np.diff(np.sin(a))
    assert hs.levy(dx, dy) * math.sqrt((dx ** 2).sum() * (dy ** 2).sum()) == pytest.approx(math.pi, rel=1e-4)
    assert hs.levy(dy, dx) == pytest.approx(-hs.levy(dx, dy))
    lead = G.normal(size=500)
    late = np.r_[np.zeros(5), lead[:-5]]
    assert hs.levy(lead, late) > 0 > hs.levy(late, lead)


def test_points_of_an_ellipse_lie_on_their_conic():
    a = np.linspace(0, 6, 80)
    u, v = 2 * np.cos(a) + .3, np.sin(a) + .5 * np.cos(a)
    off, fits, kind = hs.conic(u, v)
    assert abs(off) < 1e-4 and fits < -15 and kind < 0
    u2 = u.copy()
    u2[-1] += .3
    u3 = u.copy()
    u3[-1] -= .3
    assert hs.conic(u2, v)[0] * hs.conic(u3, v)[0] < 0
    assert hs.conic(np.linspace(.2, 3, 50), 1 / np.linspace(.2, 3, 50))[2] > 0


def test_tails_characters_zeros_and_traces():
    x = G.normal(size=4000)
    skew, kurt, short = hs.tails(np.exp(x / 2))
    assert skew > 1 and kurt > 1 and short > .5 and hs.tails(-np.exp(x / 2))[0] == pytest.approx(-skew)
    n = np.arange(96)
    wave = np.sin(2 * math.pi * 5 * n / 96 + .7)
    entropy, slow, ahead = hs.spectrum(wave)
    assert entropy < 1e-6 and slow == pytest.approx(1) and ahead == pytest.approx(math.sin(.7) / wave.std(), rel=1e-6)
    assert hs.spectrum(G.normal(size=96))[0] > .8 and hs.spectrum(np.zeros(96))[0] == 1
    # a pure wave repels its zeros completely; zeros of a random walk come in clusters
    assert hs.zeros(np.sin(2 * math.pi * np.arange(97) / 16 + .3))[0] > .85
    assert np.mean([hs.zeros(np.cumsum(G.normal(size=97)))[0] for _ in range(200)]) < .5
    turn = np.tile([1., -1.], 48)
    assert hs.zeta(turn)[0] < .5 < 1.5 < hs.zeta(turn)[1]        # never stays, always returns after two steps
    assert hs.zeta(np.r_[np.ones(60), -np.ones(4), np.ones(30)])[2] > 0


def test_graph_recurrence_wavelets_copula_break_diffusion_and_tropical():
    t = np.arange(97)
    roof, bowl = -(t - 48.) ** 2, (t - 48.) ** 2
    assert hs.graph(bowl)[0] > .5 and hs.graph(roof)[0] == pytest.approx(-hs.graph(bowl)[0])      # in a bowl everybody sees everybody
    assert hs.graph(bowl)[2] == pytest.approx(95 / 97) and abs(np.mean([hs.graph(np.cumsum(G.normal(size=97)))[0] for _ in range(200)])) < .03
    wave, noise = np.sin(2 * math.pi * np.arange(96) / 12), G.normal(size=(2, 96))
    assert hs.recur(wave, np.roll(wave, 3))[0] > .9 > .5 > hs.recur(*noise)[0]
    saw, steps = np.tile([1., -1.], 48), np.repeat([1., -1., 1., -1., 1., -1.], 16)
    assert hs.wave(saw)[0] == pytest.approx(1) and hs.wave(steps)[1] == pytest.approx(1) and hs.wave(np.repeat([0., 0, 0, 0, 0, 1], 16))[2] == 0
    rise, fall = np.zeros(96), np.zeros(96)
    rise[-8:], fall[-8:] = 1, -1
    assert hs.wave(rise)[2] > 0 > hs.wave(fall)[2]
    x = G.normal(size=96)
    assert hs.copula(x, np.exp(x))[0] == 1 and hs.copula(x, -x)[0] == 0
    only_up = np.where(x > 0, x, G.normal(size=96) - 3)
    assert hs.copula(x, only_up)[1] > .3
    size, since = hs.change(np.r_[-np.ones(72), np.ones(24)] + G.normal(0, .1, 96))
    assert size > 1 and since == pytest.approx(.25)
    path = np.zeros(97)
    for i in range(96):
        path[i + 1] = .6 * path[i] + G.normal()
    assert hs.diffusion(path)[0] > .2 > .15 > hs.diffusion(np.arange(97) + G.normal(0, .01, 97))[0]
    path[-1] = path.mean() + 5
    assert hs.diffusion(path)[1] < 0
    assert hs.tropical(np.ones(96))[0] > math.log(.95) and hs.tropical(np.ones(96))[1] > 0 > hs.tropical(-np.ones(96))[1]


def test_valleys_winding_operator_and_transport():
    assert sorted(hs.valleys(np.array([0., 3, 1, 5, 2, 9]))) == [2, 3]
    t = np.arange(97)
    assert abs(hs.topology(np.sin(2 * math.pi * t / 32))[2]) == pytest.approx((97 - 9) / 32, rel=.15)
    turn = np.array([[math.cos(.5), -math.sin(.5)], [math.sin(.5), math.cos(.5)]])
    z = [np.array([1., 0.])]
    for _ in range(95):
        z.append(turn @ z[-1])
    forecast, radius, angle = hs.operator(np.array(z))
    assert radius == pytest.approx(1, abs=.12) and angle == pytest.approx(.5 / math.pi, abs=.02)
    x = G.normal(size=24)
    assert hs.transport(x + .7, np.repeat(x, 3))[:2] == pytest.approx([.7, 0], abs=1e-9)


def test_information_and_fractal():
    move, up = G.normal(size=4000), np.ones(50)
    e, back, _ = hs.information(up, up)
    assert e == pytest.approx(0) and back == pytest.approx(1)
    e, back, _ = hs.information(move, G.normal(size=4000))
    assert e > .95 and abs(back) < .05                                             # a random walk looks the same backwards
    assert hs.information(np.r_[0, move[:-1]], move)[2] > .3 > 0
    assert hs.fractal(np.cumsum(move))[0] == pytest.approx(.5, abs=.06)


def test_every_output_has_a_word_in_russian_and_a_number():
    names = hs.outputs()
    assert len(names) == hs.COUNT + 18 and len(hs.read(G.normal(size=(96, 9)))) == hs.COUNT
    for window in (G.normal(size=(96, 9)), np.zeros((96, 9))):
        values = hs.read(window)
        assert np.isfinite(values[:72]).all()  # original adapters' contract
        assert not np.isinf(values[72:]).any()  # undefined new geometry may be NaN
    for space, name, _ in names:
        assert "окно" in hl.words(f"{space}.{name}@60")


@pytest.fixture(scope="module")
def small():
    m = market(80 * 1440)
    fill = np.arange(41 * 1440, 80 * 1440, 30)
    return m, fill


def test_no_word_and_no_sentence_knows_the_future(small, monkeypatch):
    m, fill = small
    monkeypatch.setattr(hl, "PAST", 480), monkeypatch.setattr(hl, "RENEW", 48), monkeypatch.setattr(hl, "LEAST", 100), monkeypatch.setattr(rh, "SCALES", (5, 60))
    cut = 1500
    later = {k: v.copy() for k, v in m.items()}
    for k in later:
        if k != "t":
            later[k][fill[cut]:] = later[k][fill[cut]:] * 1.7 + 1
    later["o"][fill[cut]] = m["o"][fill[cut]]
    a, b = ({w: hl.places(v) for w, v in rh.raw_words(x, None, fill, wait=lambda: None).items()} for x in (m, later))
    for w in a:
        assert np.array_equal(a[w][:cut + 1], b[w][:cut + 1], equal_nan=True), w
    assert sum(np.isfinite(a[w][:cut]).any() for w in a) > 70 and np.isnan(a["ROUGH_BOOK.price_book@5"]).all()
    one, two = hl.Language(a, (5, 60)), hl.Language(b, (5, 60))
    rng = np.random.default_rng(1)
    used = set()
    for _ in range(400):
        s = hl.canonical(hl.invent(rng, one, 2))
        assert hl.read(hl.write(s)) == s and hl.words(s)
        used.add(s[0])
        assert np.array_equal(one.value(s)[:cut + 1], two.value(s)[:cut + 1], equal_nan=True), s
    assert used == {*hl.PAIRS, *hl.SINGLES}


def world_of(rows=20_000, law=0.0, seed=1):
    """A market of half hours without costs of its own; ``law``: WHAT a joined sentence of two fields is worth."""
    g = np.random.default_rng(seed)
    n = rows * 30 + 3000
    r = g.normal(0, .0004, n)
    fill = np.arange(1440, 1440 + rows * 30, 30)
    atoms = {f"{f}.{o}@{w}": g.uniform(-1, 1, rows).astype("f4") for f, o in (("ROUGH", "price_delta"), ("RIEMANN", "distance"), ("FRACTAL", "hurst"), ("MARKET", "move_late")) for w in rh.SCALES}
    a, b = atoms["ROUGH.price_delta@60"], atoms["RIEMANN.distance@5"]
    for k in np.flatnonzero((np.abs(a) > .75) & (b > 0)):
        r[fill[k]:fill[k] + 60] += law / 60 * np.sign(a[k])
    c = 30_000 * np.exp(np.cumsum(r))
    o = np.r_[30_000, c[:-1]]
    f = np.full(n, np.nan)
    f[::480] = 1e-4
    t0 = rh.evaluate.ms("2023-06-01")
    m = {"t": t0 + np.arange(n) * data.MIN, "o": o, "c": c, "h": np.maximum(o, c), "l": np.minimum(o, c), "funding": f}
    return m, fill, atoms


@pytest.fixture
def periods(monkeypatch):
    monkeypatch.setattr(rh, "SEARCH_END", "2024-01-20"), monkeypatch.setattr(rh, "CHECK_END", "2024-05-20")
    monkeypatch.setattr(rh, "LEAST_WEEKS", 15)


def test_a_planted_law_between_two_fields_is_found_and_confirmed(periods):
    m, fill, atoms = world_of(law=.006)
    w = rh.World(m, fill, atoms, wait=lambda: None)
    state = {}
    out = rh.one_round(w, rs.Market(m), [], state, budget=1500, log=lambda *a, **k: None)
    best = out["records"][0]
    assert best["confirmed"] and best["verdict"] == "прибыльна" and {"сигнатуры путей", "риманова геометрия"} <= set(best["fields"])
    assert out["search"]["best_t"][0] > 1.5 * out["control"]["best_t"][0]
    again = rh.unpack(rh.pack(state["search"]))
    assert again == state["search"]
    second = rh.one_round(w, rs.Market(m), [out], state, budget=300, log=lambda *a, **k: None)
    first = {r["formula"] for r in out["records"]}
    assert second["needed_p"] == pytest.approx(out["needed_p"] / 3) and not first & {r["formula"] for r in second["records"]}


def test_nothing_is_confirmed_where_nothing_is(periods):
    m, fill, atoms = world_of(seed=7)
    w = rh.World(m, fill, atoms, wait=lambda: None)
    out = rh.one_round(w, rs.Market(m), [], {}, budget=1500, log=lambda *a, **k: None)
    assert not any(r["confirmed"] for r in out["records"])


def test_reported_exam_uses_the_same_closed_positions_as_the_p_value(periods):
    m, fill, atoms = world_of()
    world = rh.World(m, fill, atoms, wait=lambda: None)
    market = rs.Market(m)
    formula = "ROUGH.price_delta@60"
    how = {"low": -.7, "high": .7, "shape": "BOTH", "way": 1, "hold": 1440}
    lo, hi = world.check
    k, sides = rh.taken(world, formula, how, lo, hi)
    report, _ = rh.record(world, market, 2, 1, formula, how, int(m["t"][-1]))
    exam = report["walk_forward"]
    expected = world.net[(sides < 0).astype(int), rh.HOLDS.index(how["hold"]), k]
    assert exam["trades"] == len(k)
    assert exam["net_bps"] == round(expected.mean() * 1e4, 2)
    assert exam["p"] == rh.weekly_p(world, k, sides, how, lo, hi)[0]
    assert exam["needed_p"] == rh.confirmed_below(2)
    assert all(world.done[rh.HOLDS.index(how["hold"]), k] < rh.evaluate.ms(rh.CHECK_END))


def test_the_fast_score_is_the_simulated_strategy():
    m, fill, atoms = world_of(9000)
    w = rh.World(m, fill, atoms, wait=lambda: None)
    x = w.lang.value("ROUGH.price_delta@60")
    for shape in rh.SHAPES:
        for h, hold in enumerate(rh.HOLDS):
            for way in (1, -1):
                how = {"low": -.9, "high": .9, "shape": shape, "way": way, "hold": hold}
                tr = rh.trades(w, rs.Market(m), "ROUGH.price_delta@60", how)
                k, side = rh.taken(w, "ROUGH.price_delta@60", how)
                assert np.array_equal(tr.signal, k) and np.array_equal(tr.side, side)
                assert tr.net == pytest.approx(w.net[(side < 0).astype(int), h, k], abs=1e-12) and (tr.reason == engine.TIME).all()
                out = np.zeros((3, 3, 2, 5))
                rh._score(x, -.9, .9, w.net, w.week, -1, out)
                got = out[h, rh.SHAPES.index(shape), 0 if way == 1 else 1]
                weeks = np.bincount(w.week[k], tr.net, w.week[-1] + 1)
                assert got[1] == len(k) and got[0] == pytest.approx(weeks.mean() / (weeks.std() / math.sqrt(len(weeks)))) and got[3] + got[4] == pytest.approx(tr.net.sum())


def test_the_control_moves_every_week_and_nothing_after_the_search():
    m, fill, atoms = world_of(9000)
    w = rh.World(m, fill, atoms, wait=lambda: None)
    w.search = 7000
    x = w.mixed(5)
    assert np.array_equal(x.net[:, :, 7000:], w.net[:, :, 7000:], equal_nan=True) and (x.net[0, 0, :6720] != w.net[0, 0, :6720]).all()
    assert np.sort(x.net[0, 0, :7000]) == pytest.approx(np.sort(w.net[0, 0, :7000]))


def test_the_chance_of_a_false_discovery_is_bounded_for_ever():
    assert sum(rh.confirmed_below(n) * rh.FINAL for n in range(1, 100_000)) < rh.LEVEL


def test_an_export_made_before_the_archive_was_complete_is_noticed():
    t = np.arange(10 * 1440) * data.MIN + 20_000 * data.DAY
    buy = np.ones(len(t))
    assert data.tape_missing({"t": t, "buy": buy}) == 0
    buy[:1440] = buy[4 * 1440:] = np.nan                          # before the archive begins; the last six days
    assert data.tape_missing({"t": t, "buy": buy}) == 3
    assert data.tape_missing({"t": t, "buy": buy * np.nan}) == 0


def test_the_price_as_a_body_in_a_liquid():
    names = [o for s, o, _ in hs.outputs() if s == "FLUID"]
    read = lambda m, v, d: dict(zip(names, hs.fluid(m, v, d, hs.LATE)))                                     # noqa: E731
    n, calm = hs.LENGTH, np.zeros(hs.LENGTH)
    noise = np.random.default_rng(5).normal(0, .3, n)
    push = np.zeros(n)
    push[-6:] = 1                                                               # buyers have just pushed: the pressure relaxes downwards
    a, b = read(noise + push, calm, push), read(-noise - push, calm, -push)
    assert a["pressure"] < 0 and a["ahead"] == pytest.approx(-b["ahead"]) and a["pressure"] == pytest.approx(-b["pressure"]) and a["shock"] == pytest.approx(-b["shock"])
    assert a["reynolds"] == pytest.approx(b["reynolds"])
    free = push * 0 + noise
    assert read(free + np.r_[np.zeros(n - 24), np.full(24, 1.0)], calm, noise)["ahead"] > .5              # a rise nobody pushed
    q = np.random.default_rng(6).normal(0, 1, n)
    assert read(q * np.r_[np.full(n - 24, .2), np.full(24, 1.0)], calm, q)["thin"] > 0 > read(q * np.r_[np.full(n - 24, 1.0), np.full(24, .2)], calm, q)["thin"]
    assert read(np.full(n, 1.0), calm, q)["reynolds"] > read(np.resize([1.0, -1.0], n), calm, q)["reynolds"]
    assert hs.burgers(np.zeros(12)) == 0 and hs.burgers(np.full(12, 1.3)) == pytest.approx(1.3)            # an even stream stays as it is
    assert 0 < hs.burgers(np.r_[np.full(8, 1.5), np.zeros(4)]) < 1.5                                       # the fast part arrives, smoothed
