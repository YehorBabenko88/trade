import json
import math
import sys
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
pytest.importorskip("numba")
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))

from strategy_audit import evaluate, run_sphere, sphere_hypotheses as sh, stats

MIN = 60_000


def noise_market(seed, start="2025-12-01", end="2026-11-30"):
    rng = np.random.default_rng(seed)
    t = np.arange(evaluate.ms(start), evaluate.ms(end), MIN, dtype="i8")
    n = len(t)
    vol = 6e-4 * np.exp(.4 * np.sin(np.arange(n) / 5000))
    c = 30_000 * np.exp(np.cumsum(rng.standard_normal(n) * vol))
    o = np.r_[c[0], c[:-1]]
    h = np.maximum(o, c) * (1 + np.abs(rng.standard_normal(n)) * vol / 4)
    l = np.minimum(o, c) * (1 - np.abs(rng.standard_normal(n)) * vol / 4)
    v = np.exp(rng.standard_normal(n) * .4) * 5
    buy = v * rng.uniform(.3, .7, n)
    funding = np.full(n, np.nan)
    funding[(t % (8 * 3_600_000)) == 0] = 1e-4
    return {"t": t, "o": o, "h": h, "l": l, "c": c, "v": v, "buy": buy, "sell": v - buy, "n": np.full(n, 100.0), "poc": (o + c) / 2,
            "funding": funding, "oi": 1e5 + np.cumsum(rng.standard_normal(n)), "lsr": np.full(n, np.nan), "basis": np.full(n, np.nan)}


def test_grid_is_registered_and_every_hypothesis_has_its_grid():
    g, digest = run_sphere.grid()
    assert len(digest) == 16
    ids = {h["id"] for h in sh.HYPOTHESES}
    assert {"SPHERE_B1", "SPHERE_B2", "SPHERE_B3", "GRAVITY_G1", "GRAVITY_G2", "GRAVITY_G3", "PI_1", "PI_2"} <= ids
    for h in sh.HYPOTHESES:
        if "book" not in h["requires"] and "liquidations" not in h["requires"]:
            assert h["id"] in g["hypotheses"], h["id"]


def test_on_pure_noise_nothing_is_profitable_and_missing_data_are_refused():
    g, _ = run_sphere.grid()
    markets = {"NOISE1": noise_market(1), "NOISE2": noise_market(2)}
    cache = {s: run_sphere.prepare(m, g) for s, m in markets.items()}
    rows = sh.run_all(markets, cache, g, runs=5)
    by = {r["id"]: r for r in rows}
    for r in rows:
        assert r["verdict"] != stats.VERDICTS[0], (r["id"], r.get("walk_forward"))
    assert by["GRAVITY_ACCRETION"]["refused"] == ["NO_BOOK_HISTORY"]
    assert by["GRAVITY_LIQUIDATIONS"]["refused"] == ["NO_LIQUIDATION_HISTORY"]
    b1 = by["SPHERE_B1"]
    assert b1["variants"] == 16 and b1["trials_counted"] > evaluate.TRIALS
    # every out-of-sample fold traded a variant chosen on trades that had ended before it
    for f in b1["folds"]:
        assert f["variant"] is None or f["variant"] in b1["each_variant_before_sealed"]
    json.dumps(run_sphere._f(rows))


def test_new_condition_features_read_only_minutes_before_the_fill():
    from strategy_audit import new_features_conditions as nf
    g, _ = run_sphere.grid()
    m = noise_market(3, "2026-01-01", "2026-03-15")
    fill = np.array([60 * 1440 + 17, 62 * 1440 + 401, 70 * 1440 + 3])
    side = np.array([1.0, -1.0, 1.0])
    a = nf.Minutewise(m, run_sphere.prepare(m, g), g).at(fill, side)
    for cut in fill:
        f = {k: v.copy() for k, v in m.items()}
        f["c"][cut:] *= 1.07
        f["o"][cut:] *= 1.07
        f["h"][cut:] *= 1.09
        f["l"][cut:] *= 1.05
        f["v"][cut:] *= 9
        f["buy"][cut:] = f["v"][cut:]
        f["sell"][cut:] = 0
        b = nf.Minutewise(f, run_sphere.prepare(f, g), g).at(fill, side)
        k = fill <= cut
        for name in nf.NEW:
            np.testing.assert_array_equal(np.nan_to_num(a[name][k], nan=-9), np.nan_to_num(b[name][k], nan=-9), err_msg=name)


def test_stability_needs_the_sealed_span_and_two_periods_of_the_same_sign():
    from strategy_audit import sphere_symmetry as sy
    nan = float("nan")
    assert sy._stable({"до 2026": nan, "2026 до отложенного": .1, "отложенный": .2}, 1)
    assert not sy._stable({"до 2026": nan, "2026 до отложенного": .1, "отложенный": nan}, 1)
    assert not sy._stable({"до 2026": -.05, "2026 до отложенного": .1, "отложенный": .2}, 1)
    assert not sy._stable({"до 2026": None, "2026 до отложенного": None, "отложенный": .2}, 1)


def test_the_omori_p_agrees_with_its_interval():
    from strategy_audit import sphere_symmetry as sy
    rng = np.random.default_rng(3)
    z = rng.standard_normal(200_000)
    rows = np.sort(rng.choice(np.arange(2000, len(z) - 2000), 60, replace=False))
    eff, ci, p, _, _ = sy.omori_entry(z, rows, runs=200)
    if math.isfinite(ci[0]) and ci[0] <= 0 <= ci[1]:
        assert p >= .05
    assert p > .01                        # no law in noise


def test_the_grid_of_the_whole_history_changes_only_the_split():
    from strategy_audit import evaluate, run_sphere
    (a, one), (b, two) = run_sphere.grid(), run_sphere.grid("full")
    assert one != two
    assert all(a[k] == b[k] for k in ("sphere", "forecast", "symmetry", "hypotheses"))
    assert b["split"]["first_test"] == evaluate.FIRST_TEST and b["split"]["holdout_from"] == evaluate.HOLDOUT
    ends = [p[2] for p in b["periods"]]
    assert [p[1] for p in b["periods"]] == [None, *ends[:-1]] and ends[-1] is None and b["periods"][-1][0] == "отложенный"


def test_a_single_symbol_may_lie_in_the_directory_itself(tmp_path):
    from strategy_audit import run_sphere
    assert run_sphere.place(tmp_path, "BTCUSDT", ["BTCUSDT"]) == tmp_path
    assert run_sphere.place(tmp_path, "BTCUSDT", ["BTCUSDT", "ETHUSDT"]) == tmp_path / "BTCUSDT"
    (tmp_path / "BTCUSDT").mkdir()
    (tmp_path / "BTCUSDT" / "minutes.npz").write_bytes(b"")
    assert run_sphere.place(tmp_path, "BTCUSDT", ["BTCUSDT"]) == tmp_path / "BTCUSDT"


def test_the_trades_for_the_journal_are_those_of_the_record(tmp_path, monkeypatch):
    from strategy_audit import data, publish_research, sphere_journal as sj
    g, _ = run_sphere.grid()
    m = noise_market(4, "2026-03-01")
    cache = {"BTCUSDT": run_sphere.prepare(m, g)}
    kept = {}
    rows = sh.run_all({"BTCUSDT": m}, cache, g, runs=2, keep=kept)
    (tmp_path / "sphere").mkdir()
    sj.save(tmp_path / "sphere", m, cache["BTCUSDT"], kept)
    (tmp_path / "sphere" / "sphere-hypotheses.json").write_text(json.dumps(run_sphere._f({"meta": {"symbols": ["BTCUSDT"]}, "result": rows})), encoding="utf-8")
    got = {}

    class Store:
        def __init__(self, strategy, symbol, m, replace=False):
            got["key"] = (*strategy, symbol, replace)

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def write(self, rows):
            got["rows"] = list(rows)

        def explain(self, rows):
            got["told"] = dict(rows)

        def settings(self, records, configs):
            got["records"], got["configs"] = records, configs
    monkeypatch.setattr(publish_research, "Store", Store)
    monkeypatch.setattr(data, "load", lambda d: m)
    sj.publish(tmp_path)
    assert got["key"] == ("phase_sphere", "1.0", "BTCUSDT", True)
    assert len(got["told"]) == len(got["rows"])                                  # every trade has its own reason
    json.dumps([got["records"], got["configs"], list(got["told"].values())], allow_nan=False)
    for r in got["records"]:
        mine = [x for x in got["rows"] if x[0] == r["strategy"] + "_WF"]
        if r.get("refused"):
            assert not mine
            continue
        assert len(mine) == r["walk_forward"]["trades"] + r["holdout"]["trades"]
        past = [x[17] for x in mine if x[7].timestamp() * 1000 < evaluate.ms(g["split"]["holdout_from"])]
        if len(past) > 1:
            assert math.isclose(sum(past) / len(past) * 100, r["walk_forward"]["net_bps"], abs_tol=1e-3)
    about = [got["told"][x[1]]["level"] for x in got["rows"] if x[0].startswith("GRAVITY")]
    assert about and all(v is not None for v in about)
    turned = [got["told"][x[1]]["values"]["turn"] for x in got["rows"] if x[0].startswith("PI_1")]
    assert all(abs(v) >= 1 for v in turned)                                       # the half-turn was there at the signal (noise makes few)
    bent = [got["told"][x[1]]["values"] for x in got["rows"] if x[0].startswith("PI_2")]
    assert bent and all(v["sinuosity"] is not None and v["candles"] in (60, 240) for v in bent)


def test_a_trade_the_minutes_do_not_know_is_refused():
    from strategy_audit import engine, sphere_journal as sj
    m = noise_market(5, "2026-01-01", "2026-01-03")
    x = {"entry": np.array([100]), "exit": np.array([120]), "side": np.array([1]), "reason": np.array([engine.TIME]), "gross": np.array([m["c"][120] / m["o"][100] - 1]), "net": np.array([-.01])}
    sj.check(m, x)
    with pytest.raises(AssertionError):
        sj.check(m, {**x, "gross": x["gross"] + .05})
