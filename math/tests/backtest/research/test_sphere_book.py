import json
import sys
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("numba")
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_sphere_hypotheses import MIN, noise_market
from strategy_audit import evaluate, run_sphere, sphere_book as sb, sphere_hypotheses as sh, stats


def noise_book(m, seed=5):
    rng, n, c = np.random.default_rng(seed), len(m["t"]), m["c"]
    b = {"mid": c.copy(), "reach_bps": np.full(n, 50.0)}
    for k in ("bid_5", "ask_5"):
        b[k] = np.exp(rng.standard_normal(n) * .3) * 1e6
    for k in ("eaten_bid", "eaten_ask", "pulled_bid", "pulled_ask"):
        b[k] = np.where(rng.random(n) < .3, rng.exponential(1e6, n), 0.0)
    for s in ("bid", "ask"):
        b[f"wall_{s}_bps"], b[f"wall_{s}_usd"], b[f"wall_{s}_prev_left"] = rng.uniform(0, 20, n), rng.exponential(1e6, n), rng.random(n)
    return b


def noise_forced(m, seed=6):
    rng, n = np.random.default_rng(seed), len(m["t"])
    return {k: np.where(rng.random(n) < .05, rng.exponential(1e4, n), 0.0) for k in ("longs", "shorts")}


def flat(n, price=100.0):
    t = evaluate.ms("2024-01-01") + np.arange(n, dtype="i8") * MIN
    return {"t": t, **{k: np.full(n, price) for k in "ohlc"}}


def quiet_book(n, price=100.0):
    return {k: np.full(n, np.nan) for k in sb.FIELDS} | {"mid": np.full(n, price), "reach_bps": np.full(n, 30.0)}


def test_the_grid_from_2021_keeps_the_52_variants_and_seals_2025_and_2026():
    (a, one), (b, two) = run_sphere.grid("full"), run_sphere.grid("full2021")
    assert one != two and all(a[k] == b[k] for k in ("sphere", "forecast", "symmetry", "hypotheses"))
    size = lambda h: int(np.prod([len(v) for v in h["grid"].values()]))
    assert sum(map(size, b["hypotheses"].values())) == 52 and sum(map(size, b["book_hypotheses"].values())) == 12
    sp = b["split"]
    assert sp["first_test"] == "2021-01-01" and sp["holdout_from"] == "2025-01-01"
    assert [p[1:] for p in sp["sealed_parts"]] == [["2025-01-01", "2026-01-01"], ["2026-01-01", "2027-01-01"]]
    assert [p[1] for p in b["periods"]] == [None, *[p[2] for p in b["periods"][:-1]]] and b["periods"][-1][2] is None


def test_records_lie_on_their_minutes_and_silence_is_not_zero(tmp_path):
    m = flat(4000)
    assert sb.load_book(tmp_path, m["t"]) is None and sb.load_forced(tmp_path, m["t"]) is None
    (tmp_path / "book-minutes").mkdir()
    names = ["t", *sb.FIELDS]
    row = np.arange(len(names), dtype="f8")
    row[0] = m["t"][7] + 59_000
    np.savez(tmp_path / "book-minutes" / "2024-01-01.npz", rows=np.array([row]), columns=np.array(names))
    b = sb.load_book(tmp_path, m["t"])
    assert b["mid"][7] == 1 and np.isfinite(b["mid"]).sum() == 1
    (tmp_path / "outside").mkdir(exist_ok=True)
    (tmp_path / "outside" / "forced.csv").write_text(f"1,{m['t'][100] + 5},50.00\n2,{m['t'][100] + 9},-20.00\n2,{m['t'][100] + 9},-20.00\n")
    state = tmp_path / "outside" / "forced.json"
    state.write_text(json.dumps({"at": int(m["t"][0]) - 5 * sb.DAY}))
    assert sb.load_forced(tmp_path, m["t"]) is None                          # years that are not whole are not a history
    state.write_text(json.dumps({"at": int(m["t"][3000])}))
    f = sb.load_forced(tmp_path, m["t"])
    assert (f["longs"][100], f["shorts"][100], f["longs"][200]) == (50, 20, 0) and np.isnan(f["longs"][[99, 3000]]).all()


def test_accretion_reads_only_closes_before_the_touch():
    n = 200
    b = quiet_book(n)
    b["ask_5"] = np.full(n, 10.0)
    b["ask_5"][99] = 20.0
    t = flat(n)["t"]
    rows, side = np.array([100, 100, 150, 5]), np.array([1, -1, 1, 1])
    got = sb.accretion(t, b, rows, side, 15)
    assert got[0] == pytest.approx(np.log(2)) and np.isnan(got[[1, 3]]).all() and got[2] == 0
    b["ask_5"][100:] = 99
    assert sb.accretion(t, b, rows[:1], side[:1], 15)[0] == got[0]
    t2 = t.copy()
    t2[95:] += MIN
    assert np.isnan(sb.accretion(t2, b, rows[:1], side[:1], 15)[0])


def test_a_wall_is_eaten_pulled_or_lost_from_sight():
    n = 60
    def run(**at):
        m, b = flat(n), quiet_book(n)
        b["wall_bid_bps"][10:13], b["wall_bid_usd"][10:13] = 10.0, 5e6       # a bid of 99.9 seen at three closes
        b["wall_bid_prev_left"][13] = 0.0
        for k, v in at.items():
            (b if k in b else m)[k][13] = v
        x = sb.episodes(m, b, 2)
        assert len(x) == 1 and tuple(x[0, [0, 1, 2, 4]]) == (10, 13, -1, 3)
        return x[0, 3]
    assert run() == sb.PULLED
    assert run(l=99.9) == sb.EATEN
    assert run(wall_bid_prev_left=.8) == 0                                    # still there, another one is larger
    assert run(reach_bps=5.0) == 0 and run(mid=np.nan) == 0                   # not seen is not gone
    m, b = flat(n), quiet_book(n)
    b["wall_bid_bps"][10:13], b["wall_bid_usd"][10:13] = 1.0, 5e6
    assert not len(sb.episodes(m, b, 2))


def test_competing_risks_against_known_truth():
    rng, n = np.random.default_rng(1), 40_000
    T, e = rng.integers(1, 30, n), rng.integers(1, 3, n)
    inc = sb.incidence(T, e, [5, 20])
    for cause in (1, 2):
        assert inc[cause] == pytest.approx([((T <= k) & (e == cause)).mean() for k in (5, 20)])
    # Fine and Gray's own simulation: P(T <= t, 1 | x) = 1 - (1 - p (1 - exp(-t)))^exp(b x)
    x, b, p = rng.standard_normal(n), .5, .4
    full = 1 - (1 - p) ** np.exp(b * x)
    first = rng.random(n) < full
    u = rng.random(n) * full
    t1 = -np.log(1 - (1 - (1 - u) ** np.exp(-b * x)) / p)
    t = np.where(first, t1, rng.exponential(1, n))
    minutes, cause = np.ceil(t * 20).astype("i8"), np.where(first, 1, 2)
    cens = rng.integers(1, 120, n)
    w = sb.fine_gray(np.minimum(minutes, cens), np.where(minutes <= cens, cause, 0), np.column_stack([x, rng.standard_normal(n)]), 1, 60)
    assert w == pytest.approx([b, 0], abs=.04)
    assert sb.fine_gray(minutes[:100], cause[:100], x[:100, None], 1, 60) is None


def test_bursts_follow_the_closing_orders_and_need_a_known_tape():
    m = flat(12 * 1440)
    f = {"longs": np.ones(len(m["t"])), "shorts": np.ones(len(m["t"]))}
    f["longs"][11 * 1440] = 1e6
    rows, side = sb.bursts(m["t"], f, .999, 60)
    assert rows.tolist() == [11 * 1440] and side.tolist() == [-1]            # closed longs are sold
    f["longs"][11 * 1440 - 2] = np.nan
    assert sb.bursts(m["t"], f, .999, 60)[0].tolist() == [11 * 1440 + 3]     # only when its five minutes are known


def test_with_records_the_new_checks_run_and_noise_earns_nothing():
    g, _ = run_sphere.grid("full2021")
    g["split"] = g["split"] | {"first_test": "2026-04-01", "holdout_from": "2026-07-01", "sealed_parts": [["a", "2026-07-01", "2026-08-01"], ["b", "2026-08-01", "2026-09-01"]]}
    m = noise_market(7, "2026-01-01", "2026-09-01")
    c = run_sphere.prepare(m, g)
    bare = {r["id"]: r for r in sh.run_all({"X": m}, {"X": c}, g, runs=2)}
    assert bare["GRAVITY_ACCRETION"]["refused"] == bare["GRAVITY_EVAPORATION"]["refused"] == ["NO_BOOK_HISTORY"]
    assert bare["GRAVITY_BITFINEX"]["refused"] == ["NO_LIQUIDATION_HISTORY"]
    c = c | {"book": noise_book(m), "forced": noise_forced(m)}
    by = {r["id"]: r for r in sh.run_all({"X": m}, {"X": c}, g, runs=2)}
    assert by["GRAVITY_LIQUIDATIONS"]["refused"] == ["NO_LIQUIDATION_HISTORY"]      # Bitfinex does not stand in for Bybit
    for k in ("GRAVITY_ACCRETION", "GRAVITY_EVAPORATION", "GRAVITY_BITFINEX"):
        r = by[k]
        assert r["variants"] == 4 and r["verdict"] != stats.VERDICTS[0], k
        assert sum(x["trades"] for x in r["holdout_parts"].values()) == r["holdout"]["trades"] > 0
    for k in ("SPHERE_B1", "PI_2", "GRAVITY_G1"):
        assert by[k]["each_variant_before_sealed"] == bare[k]["each_variant_before_sealed"]
    res = sb.part({"X": m}, {"X": c}, g)["X"]
    lo, hi = res["accretion"]["15m"]["gap"]["ci"]
    assert lo < 0.02 and hi > -0.02
    assert sum(v["walls"] for v in res["evaporation"]["by_year"].values()) == res["evaporation"]["all"]["walls"] > 1000
    assert res["cascade_bitfinex"]["matched"] > 30
    json.dumps(run_sphere._f(res))


def test_trades_of_the_records_do_not_know_the_future():
    g, _ = run_sphere.grid("full2021")
    m = noise_market(8, "2026-01-01", "2026-04-01")
    c = run_sphere.prepare(m, g) | {"book": noise_book(m), "forced": noise_forced(m)}
    def signals(c):
        got = {}
        sb.build({"X": m}, {"X": c}, g, lambda m, rows, side, hold, level=None: got.setdefault(len(got), (np.array(rows), np.array(side))))
        return got
    a, cut = signals(c), 70 * 1440 + 11
    later = c | {k: {f: np.where(np.arange(len(v)) >= cut, v * 9 + 7, v) for f, v in c[k].items()} for k in ("book", "forced")}
    for k, (rows, side) in signals(later).items():
        old = a[k][0] < cut
        assert old.any()
        np.testing.assert_array_equal(rows[rows < cut], a[k][0][old])
        np.testing.assert_array_equal(side[rows < cut], a[k][1][old])


def test_shuffled_hours_are_no_null_for_an_hour():
    m = noise_market(9, "2026-01-01", "2026-02-15")
    g, _ = run_sphere.grid()
    c = {"X": run_sphere.prepare(m, g)}
    rows = run_sphere.part_pi({"X": m}, c, reps=5)
    assert {r["N"] for r in rows if r["null"] == "N2"} == {240, 1440, 10080} and {r["N"] for r in rows if r["null"] == "N1"} >= {60}


def test_export_since_takes_only_symbols_that_are_old_enough(monkeypatch):
    import datetime as dt
    import types
    from strategy_audit import data
    class Con:
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def execute(self, _): return self
        def fetchall(self): return [("AAA", dt.datetime(2020, 3, 1)), ("BBB", dt.datetime(2022, 1, 1))]
    monkeypatch.setitem(sys.modules, "psycopg", types.SimpleNamespace(connect=lambda *a, **k: Con()))
    monkeypatch.setenv("POSTGRES_DSN", "x")
    assert data.symbols_since(2020) == (["AAA"], ["BBB"])
