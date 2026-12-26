"""Levels, book and template parts of the strategy audit: labels are right, nothing is taken from later."""
import sys
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))

from math_research_methods import book_minutes                                                        # noqa: E402
from strategy_audit import books, catalogue, data, engine, levels as lv, publish, run_book, run_journal, run_levels, run_new, run_templates  # noqa: E402

T0 = 1_700_006_400_000 // data.DAY * data.DAY


def scan(rows, level=100.0, side=1):
    """Events of one level on (high, low, close) bars; ATR 1."""
    h, l, c = (np.array(x, "f8") for x in zip(*rows))
    ev, dead = lv._scan(h, l, c, np.ones(len(c)), np.array([level]), np.array([side]), np.array([1]),
                        lv.NEAR, lv.AWAY, lv.MAX_AGE, lv.CONFIRM, lv.RETEST_BARS)
    return [(int(e[0]), lv.KINDS[int(e[1])], int(e[2]), int(e[7])) for e in ev], int(dead[0])


FAR, OVER = (98.5, 98, 98.2), (101.5, 100.5, 101)


def test_events_of_one_level():
    assert scan([FAR, FAR, (99.95, 98, 98.5), FAR])[0] == [(2, "BOUNCE", -1, -1)]
    assert scan([FAR, FAR, (100.8, 98, 98.5), FAR])[0] == [(2, "FALSE", -1, -1)]
    # closed beyond, back within three bars: the break is an event at its own bar, its label is "not held"
    assert scan([FAR, FAR, OVER, OVER, FAR, FAR])[0] == [(2, "BREAK", 1, 0), (4, "FALSE", -1, -1)]
    got, dead = scan([FAR, FAR] + [OVER] * 5 + [(101, 100.05, 100.6), OVER, OVER])
    assert got == [(2, "BREAK", 1, 1), (7, "RETEST", 1, -1)]
    assert dead <= 8


def test_events_are_symmetric():
    rows = [FAR, FAR, OVER, OVER, FAR, (99.95, 98, 98.5), FAR, OVER, OVER, OVER, OVER, (101, 100.05, 100.6), OVER]
    down = [(200 - l, 200 - h, 200 - c) for h, l, c in rows]
    up, low = scan(rows)[0], scan(down, side=-1)[0]
    assert len(up) >= 4
    assert low == [(i, k, -s, x) for i, k, s, x in up]


def market(days=60, seed=5):
    n = days * 1440
    r = np.random.default_rng(seed)
    c = 40_000 * np.exp(np.cumsum(r.normal(0, 6e-4, n)))
    o = np.r_[c[0], c[:-1]]
    v = r.lognormal(0, 1, n)
    buy = v * r.uniform(.2, .8, n)
    return {"t": T0 + np.arange(n) * data.MIN, "o": o, "h": np.maximum(o, c) * (1 + r.random(n) * 3e-4),
            "l": np.minimum(o, c) * (1 - r.random(n) * 3e-4), "c": c, "v": v, "buy": buy, "sell": v - buy,
            "n": np.ceil(v * 50), "funding": np.zeros(n)}


def book_rows(m, seed=6):
    r = np.random.default_rng(seed)
    rows = {k: r.lognormal(12, 1, len(m["t"])) for k in book_minutes.COLUMNS}
    rows["t"] = m["t"].astype("f8")
    return rows


@pytest.fixture(scope="module")
def two():
    full = market()
    cut = 47 * 1440 + 617
    short = {k: v[:cut] for k, v in full.items()}
    rows = book_rows(full)
    return [(m, lv.Levels(m), lv.Tape(m), lv.Book(m, {k: v[:len(m["t"])] for k, v in rows.items()})) for m in (full, short)]


@pytest.mark.parametrize("find", [lv.swings, lambda b: lv.periods(b, 15)], ids=["swings", "periods"])
def test_a_level_is_known_when_the_bar_that_completes_it_has_closed(find):
    b = data.resample(market(3), 15)
    every = np.array(find(b))
    assert len(every[0]) > 40
    for n in range(10, len(b["t"])):
        now = b["t"][n - 1] + 15 * data.MIN
        assert np.array_equal(np.array(find({k: v[:n] for k, v in b.items()})), every[:, every[2] <= now])


@pytest.mark.parametrize("name", list(lv.FAMILIES))
def test_later_prices_change_neither_events_nor_their_features(two, name):
    (_, L, tape, book), (m, L2, tape2, book2) = two
    a, b = L.events[name], L2.events[name]
    # The fill row does not exist yet for an event of the last minute.
    na, nb = (int((e["t"] < m["t"][-1]).sum()) for e in (a, b))
    assert na == nb and (na > 0 or name in ("swing_1d", "period_1w"))
    for k in ("t", "kind", "dir", "level", "extreme", "visits", "age", "close", "atr", "fill"):
        assert np.array_equal(a[k][:na], b[k][:nb], equal_nan=True), k
    x, y = lv.features(L, tape, book, name), lv.features(L2, tape2, book2, name)
    for k in x:
        assert np.allclose(np.asarray(x[k][:na], "f8"), np.asarray(y[k][:nb], "f8"), equal_nan=True), k
    floor = lambda e: e["close"] * (1 + .012 * e["dir"])                                              # noqa: E731
    assert np.array_equal(L.target(name, floor(a))[:na], L2.target(name, floor(b))[:nb], equal_nan=True)


def test_the_label_of_a_break_is_no_input(two):
    _, L, tape, book = two[0]
    assert "held" not in lv.features(L, tape, book, "swing_1h")


def test_book_confirmations_are_signed_to_the_trade():
    m = market(1)
    rows = book_rows(m)
    for name in ("near_bid_avg", "near_ask_avg"):
        rows[name] = np.full(len(m["t"]), 100.0)
    rows["near_ask_avg"][595:600] = 20.0                    # asks went away before minute 600
    rows["eaten_ask"][:] = rows["eaten_bid"][:] = 0
    rows["eaten_ask"][597] = 80.0
    rows["near_ask_avg"][600:] = 1e9                        # the fill minute itself must not be seen
    x = lv.Book(m, rows).at(np.array([600, 600]), np.array([1, -1]))
    assert x["imbalance"][0] == pytest.approx(80 / 120) and x["imbalance"][1] == pytest.approx(-80 / 120)
    assert x["front_left"][0] < .3 and x["back_left"][1] < .3
    assert x["eaten_front"][0] > .8 and x["eaten_front"][1] == 0
    gone = {k: v[:500] for k, v in rows.items()}
    assert np.isnan(lv.Book(m, gone).at(np.array([600]), np.array([1]))["imbalance"]).all()


def test_stops_are_behind_the_level_and_never_nearer_than_allowed(two):
    e = two[0][1].events["swing_15m"]
    s = run_levels.stops(e)
    far = (e["close"] - s) * e["dir"]
    assert (far >= .5 * e["atr"] * (1 - 1e-9)).all() and (far >= 18e-4 * e["close"] * (1 - 1e-9)).all()
    broke = e["kind"] == lv.BREAK
    assert ((e["level"] - s)[broke] * e["dir"][broke] > 0).all()
    false = e["kind"] == lv.FALSE
    assert ((e["extreme"] - s)[false] * e["dir"][false] > 0).all()


def test_forecasts_are_fitted_on_the_past_only():
    n = 3 * 365 * 24
    t = 1_609_459_200_000 + np.arange(n) * 3_600_000          # 2021-01-01
    r = np.random.default_rng(1)
    x = r.normal(size=n)
    y = 20 * x + r.normal(0, 30, n)
    side = run_templates.forecast_side(x, y, t, 5.0)
    first = np.flatnonzero(side)[0]
    assert t[first] >= t[0] + 270 * data.DAY
    assert (side[first:] * np.sign(x[first:]) >= 0).mean() > .95
    k = int(np.searchsorted(t, 1_656_633_600_000))            # 2022-07-01, a refit
    later = y.copy()
    later[k - 2:] *= -50
    assert np.array_equal(side[:k], run_templates.forecast_side(x, later, t, 5.0)[:k])
    after = slice(k, k + 24 * 180)
    assert np.array_equal(side[after], run_templates.forecast_side(x, later, t, 5.0)[after])


def test_missing_costs_are_added_to_the_journal():
    m = market(1)
    m["funding"] = np.zeros(len(m["t"]))
    m["funding"][480] = 1e-4
    row = [1, m["t"][400] + 5, m["t"][500] + 5, 1, engine.TP, .02, .019, .01, .02]
    rows = np.array([row, [*row[:3], -1, *row[4:]]], "f8")
    stored = run_journal.trades(m, rows, False)
    more = run_journal.trades(m, rows, True)
    assert stored.net.tolist() == [.019, .019]
    slip = 2 * engine.COSTS.slip_bps / 1e4
    assert more.net.tolist() == pytest.approx([.019 - slip - 1e-4, .019 - slip + 1e-4])
    assert (more.entry[0], more.exit[0]) == (400, 500)


def test_book_days_are_read_back_for_the_templates(tmp_path):
    m = market(2)
    columns = np.array(book_minutes.COLUMNS)
    x = book_rows(m)
    rows = np.column_stack([x[c] for c in book_minutes.COLUMNS])
    rows[7, 1:] = np.nan
    (tmp_path / "book-minutes").mkdir()
    for d in range(2):
        day = np.datetime64(int(m["t"][0]) // data.DAY + d, "D")
        np.savez(tmp_path / "book-minutes" / f"{day}.npz", rows=rows[d * 1440:(d + 1) * 1440], columns=columns)
    assert np.array_equal(books.load(tmp_path)["t"], m["t"])
    got = run_book._book_rows(tmp_path, int(m["t"][0]), int(m["t"][-1]) + 1)
    assert [r["t"] for r in got] == m["t"].tolist()
    assert all(v is None for k, v in got[7].items() if k != "t") and len(got[7]) > 5


@pytest.mark.parametrize("tf", list(run_book.TIMEFRAMES))
def test_every_book_template_is_audited_on_both_sides(tf):
    from math_backtest.research.book_strategies import TEMPLATES
    names = [n for n, _ in run_book.documents(tf)]
    assert {n.split("/")[0] for n in names} == set(TEMPLATES)
    assert all(n.replace("/long", "/short") in names for n in names)


@pytest.mark.parametrize("minutes", catalogue.TIMEFRAMES.values())
def test_catalogue_features_do_not_change_when_later_minutes_arrive(two, minutes):
    out = []
    for m, L, tape, book in two:
        b = data.resample(m, minutes)
        if b["i1"][-1] >= len(m["t"]):
            b = {k: v[:-1] for k, v in b.items()}
        r = np.random.default_rng(3)
        n = len(two[0][0]["t"])
        extra = {"oi": 1e5 + r.normal(0, 100, n).cumsum(), "lsr": r.random(n), "basis": r.normal(0, 1e-4, n),
                 "funding": np.where(two[0][0]["t"] % data.FUNDING_MS == 0, r.normal(1e-4, 1e-4, n), np.nan)}
        m = dict(m, **{k: v[:len(m["t"])] for k, v in extra.items()})
        regime = [np.arange(len(m["t"])) // 5000 % 3] * 2
        x, cat = catalogue.features(m, b, minutes, L, tape, book, regime)
        out.append((x, cat, len(b["t"])))
    (x, cat, _), (y, _, n) = out
    assert len(x) > 60 and set(y) <= set(x)
    for k in x:
        got = y.get(k, np.zeros(n))                        # a pattern that has not happened yet
        assert np.allclose(x[k][:n], got, equal_nan=True, atol=1e-6), k
    used = [k for k, v in x.items() if np.isfinite(v).any() and np.nanstd(v) > 0]
    assert len(used) > .8 * len(x)


def test_the_catalogue_finds_a_planted_effect_and_no_other():
    n = 20_000
    r = np.random.default_rng(4)
    t = T0 + np.arange(n) * 15 * data.MIN
    good, noise = r.normal(size=n), np.convolve(r.normal(size=n + 49), np.ones(50) / 7, "valid")
    ahead = 1e-3 * (.05 * good + r.normal(size=n))
    wins = {"long": (ahead > 0).astype("f8"), "short": (ahead < 0).astype("f8")}
    dev, late = np.arange(n) < 16_000, np.arange(n) >= 16_100
    rec, rows = catalogue.examine("good", "15m", good, False, ahead, wins, t, dev, late)
    other, other_rows = catalogue.examine("noise", "15m", noise, False, ahead, wins, t, dev, late)
    catalogue.correct([rec, other], rows + other_rows)
    assert rec["q_ic"] < .001 and rec["ic"] == pytest.approx(.05, abs=.02) and rec["q_mi"] < .05
    assert other["q_ic"] > .05 and other["q_mi"] > .05
    assert rows[0]["mean_bps"] < rows[-1]["mean_bps"] and rows[-1]["q_plus1_long"] < .05


def test_the_forward_return_starts_after_the_bar_and_stops_at_a_gap():
    m = market(1)
    keep = np.arange(1440) != 700
    m = {k: v[keep] for k, v in m.items()}
    b = data.resample(m, 15)
    f = catalogue.forward(m, b, 15)
    i = b["i1"][3]
    assert f[3] == m["o"][i + 15] / m["o"][i] - 1
    gap = np.isnan(f)
    assert gap[-2:].all() and gap.sum() == 3 and b["t"][np.flatnonzero(gap)[0]] == T0 + 675 * data.MIN


def test_z_scores_use_the_values_before():
    x = np.r_[np.arange(10.0), 1000.0]
    z = catalogue.z_last(x, 10)
    assert z[10] == pytest.approx((1000 - 4.5) / np.arange(10).std()) and np.isnan(z[:5]).all()


def test_the_composite_forecast_learns_from_finished_returns_only():
    n = 6 * 365 * 3
    t = 1_577_836_800_000 + np.arange(n) * 8 * 3_600_000       # 2020-01-01
    r = np.random.default_rng(8)
    x = r.normal(size=(n, 5))
    x[::50, 3] = np.nan
    y = .002 * x[:, 0] + r.normal(0, .003, n)
    y[-3:] = np.nan
    end = int(t[-1]) + 1
    f = run_new.forecast(x, y, t, data.DAY, end)
    seen = np.isfinite(f)
    assert t[seen][0] == 1_609_459_200_000 + 181 * data.DAY    # 2021-07-01: a year of data at 2021-01-01 is not complete
    assert np.corrcoef(f[seen], x[seen, 0])[0, 1] > .9
    k = int(np.searchsorted(t, 1_672_531_200_000))             # 2023-01-01
    other, xx = y.copy(), x.copy()
    other[k - 8:] = 9.0                                        # returns not finished before the embargo
    xx[k:] *= -1
    assert np.array_equal(f[:k], run_new.forecast(xx, other, t, data.DAY, end)[:k], equal_nan=True)
    g = run_new.forecast(x, other, t, data.DAY, end)
    assert np.array_equal(f[k:k + 500], g[k:k + 500])


def test_daily_atr_is_of_finished_days():
    m = market(40)
    noon = m["t"][0] + 30 * data.DAY + data.DAY // 2
    a = run_new.daily_atr(m, np.array([noon, noon + 1000]))
    cut = {k: v[:30 * 1440] for k, v in m.items()}
    assert a[0] == a[1] == run_new.daily_atr(cut, np.array([noon]))[0] > 0


def test_new_rules_trade_against_the_crowd_and_not_on_missing_values():
    n = 4
    x = {"lsr_z30d": np.array([-2.5, 2.5, np.nan, 0]), "close_in_range": np.array([.05, .95, .05, np.nan]),
         "vwap_day": np.array([-3, 3, np.nan, -3.0]), "ret_16bars_sigma": np.array([3, -3, 3, np.nan]),
         "regime_trend": np.array([1, -1, -1, 1]), "regime_vol": np.zeros(n)}
    got = run_new.rules(x)
    assert all(v.tolist() == ([1, -1, 0, 0] if k.endswith("both") else [1, 0, 0, 0]) for k, v in got["CROWD_CONTRA"].items())
    for name in ("STRETCH_REVERSION", "TREND_BARRIER"):
        assert all(v.tolist() == [1, -1, 0, 0] for v in got[name].values())


def test_a_lag_delays_only_what_the_exchange_publishes():
    m = {k: np.arange(5.0) for k in ("c", "oi", "lsr", "basis")}
    got = run_new.delayed(m, 2)
    assert got["lsr"][2:].tolist() == [0, 1, 2] and np.isnan(got["oi"][:2]).all() and got["c"].tolist() == m["c"].tolist()
    assert run_new.delayed(m, 0)["basis"].tolist() == m["basis"].tolist()


def test_published_trades_carry_the_prices_and_results_of_the_audit(tmp_path):
    m = market(2)
    idx = np.array([100, 900])
    px = m["o"][idx]
    side = np.array([1, -1])
    tr = engine.simulate(m, idx, side, px * (1 - side * .004), np.full(2, np.nan), np.full(2, 300))
    publish.save(tmp_path, {"crowd: contra": {"BASE": tr, "2026": tr.take(np.array([True, False]))}})
    assert sorted(f.stem for f in (tmp_path / "audit-trades").iterdir()) == ["CROWD_CONTRA_2026", "CROWD_CONTRA_BASE"]
    with np.load(tmp_path / "audit-trades" / "CROWD_CONTRA_BASE.npz") as z:
        got = publish.rows(m, "CROWD_CONTRA_BASE", z["rows"], "BTCUSDT")
    assert len(got) == 2 and all(len(r) == publish.SQL.count("%s") for r in got)
    for r, s, n, g in zip(got, side, tr.net, tr.gross):
        entry, target, stop, leave, fees, net = r[9], r[11], r[12], r[14], r[17], r[18]
        assert (target - entry) * s > .01 * entry and (entry - stop) * s == pytest.approx(.004 * entry)
        assert (leave / entry - 1) * s == pytest.approx(g) and net == pytest.approx(100 * n) and fees > 0
    assert len(publish.label("a" * 80, "2026")) == 40


def test_a_level_closed_through_before_the_atr_exists_gives_no_break_later():
    n = 40
    px = np.full(n, 99.0)
    px[10:] = 101.0                                              # through the level at 100 while the ATR is not known
    a = np.where(np.arange(n) < 20, np.nan, .5)
    ev, dead = lv._scan(px + .1, px - .1, px, a, np.array([100.0]), np.array([1]), np.array([5]), lv.NEAR, lv.AWAY, lv.MAX_AGE,
                        lv.CONFIRM, lv.RETEST_BARS)
    assert len(ev) == 0 and dead[0] == 10
    a[:] = .5
    ev, _ = lv._scan(px + .1, px - .1, px, a, np.array([100.0]), np.array([1]), np.array([5]), lv.NEAR, lv.AWAY, lv.MAX_AGE,
                     lv.CONFIRM, lv.RETEST_BARS)
    assert [int(x) for x in ev[0, :2]] == [10, lv.BREAK]


def test_confluence_uses_the_profile_of_the_day_before_only(two):
    L = lv.Levels(two[0][0])
    name = "swing_15m"
    e = L.events[name]
    L.confluence(name)
    days, area = L._profile
    later = e["t"] // data.DAY - 1
    k = int(later[len(later) // 2])
    L._profile = days[days < k], area[:, days < k]              # that day has no profile: older ones do not stand in
    assert not L.confluence(name)[1][later == k].any()
