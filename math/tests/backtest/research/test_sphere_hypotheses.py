import json

import numpy as np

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
