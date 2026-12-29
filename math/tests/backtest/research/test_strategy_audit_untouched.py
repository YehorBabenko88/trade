"""Strategies on untouched targets: brute force agrees, nothing looks ahead, the entry check finds wrong entries."""
from dataclasses import replace
from pathlib import Path
import sys

import pytest

np = pytest.importorskip("numpy")
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))
from strategy_audit import data, engine, run_untouched as ru, stats  # noqa: E402

MIN = data.MIN
T0 = 1_600_041_600_000 // data.DAY * data.DAY


def market(n=60 * 1440, seed=5):
    r = np.random.default_rng(seed)
    c = np.round(20_000 * np.exp(np.cumsum(r.normal(0, .0009, n))), 1)
    o = np.r_[20_000.0, c[:-1]]
    h = np.round(np.maximum(o, c) + r.exponential(6, n), 1)
    l = np.round(np.minimum(o, c) - r.exponential(6, n), 1)
    t = T0 + np.arange(n) * MIN
    buy, sell = r.exponential(5, n), r.exponential(5, n)
    fund = np.where(t % data.FUNDING_MS == 0, .0001, np.nan)
    return {"t": t, "o": o, "h": h, "l": l, "c": c, "v": buy + sell, "buy": buy, "sell": sell, "n": np.full(n, 50.0),
            "poc": np.round((h + l) / 2, 1), "oi": 1e5 + np.cumsum(r.normal(0, 10, n)), "basis": r.normal(0, 1e-4, n), "lsr": np.full(n, 1.1), "funding": fund}


def cluster_bars(m):
    out = {}
    for tf, width in (("5m", 5), ("15m", 15), ("1h", 60), ("4h", 240), ("1d", 1440)):
        b = data.resample(m, width)
        b["poc"] = np.round((b["h"] + b["l"]) / 2, 1)
        out[tf] = b
    return out


def everything(m):
    r = np.random.default_rng(1)
    t = np.sort(r.choice(np.arange(T0, T0 + 60 * data.DAY, 15 * MIN), 400, replace=False))
    e = {"known": t, "side": r.choice([-1, 1], 400)}
    e = {k: v[t <= m["t"][-1] + MIN] for k, v in e.items()}
    hours = data.resample(m, 60)
    candles = {"1h": (hours["t"] + 60 * MIN, np.sign(hours["c"] - hours["o"])), "4h": (hours["t"] + 60 * MIN, np.sign(hours["o"] - hours["c"]))}
    known = ru.Known(m, e, None, candles, stats.regimes(m))
    return ru.signals(m, ru.targets(m, cluster_bars(m)), known)


@pytest.fixture(scope="module")
def world():
    m = market()
    atr = ru.rc.atr_known(data.resample(m, 60), m["t"] + MIN)
    return m, everything(m), atr


def test_signals_agree_with_a_plain_search(world):
    m, sig, _ = world
    s = ru.targets(m, cluster_bars(m))["POC_4H"]
    want = {}
    for p, a in zip(s["price"], s["start"]):
        for j in range(a, len(m["t"]) - 1):
            if m["l"][j] <= p * (1 + ru.TOUCH) and m["h"][j] >= p * (1 - ru.TOUCH):
                break
            if abs(m["c"][j] / p - 1) >= .025:
                key = j + 1, 1 if p > m["c"][j] else -1
                want.setdefault(key, p)                          # targets come oldest first
                break
    q = sig["TOWARD", "POC_4H", 1]
    assert dict(zip(zip(q["fill"].tolist(), q["side"].tolist()), q["target"].tolist())) == want and len(want) > 30


def test_density_counts_the_untouched_pocs_of_the_zone(world):
    m, sig, _ = world
    q = sig["TOWARD", "POC_1M", 0]
    price = m["poc"][:-1]
    dead = ru.first_touch(m, price, np.arange(1, len(m["t"])))
    zone = np.floor(np.log(price) / ru.ZONE)
    for k in range(0, len(q["fill"]), max(1, len(q["fill"]) // 40)):
        now = q["fill"][k] - 1
        live = (np.arange(1, len(m["t"])) <= now) & (dead > now) & (np.abs(zone - np.floor(np.log(q["target"][k]) / ru.ZONE)) <= 1)
        assert q["x"]["density"][k] == live.sum()


def test_nothing_after_the_decision_changes_a_signal(world):
    m, sig, _ = world
    cut = 41 * 1440
    short = everything({k: v[:cut] for k, v in m.items()})
    for key, q in short.items():
        full = sig[key]
        old = full["fill"] < cut
        assert np.array_equal(full["id"][old], q["id"]), key
        assert np.array_equal(full["target"][old], q["target"])
        for name, v in q["x"].items():
            assert np.allclose(full["x"][name][old], v, equal_nan=True, rtol=1e-9, atol=1e-9), (key, name)


def test_every_entry_passes_the_check_and_a_wrong_one_does_not(world):
    m, sig, atr = world
    seen = 0
    for (mode, family, step), q in sig.items():
        away = ru.AWAY[step] if mode == "TOWARD" else None
        tr = ru.simulate(m, q, np.arange(len(q["fill"])), mode, atr)
        ok = ru.verify(m, q, tr, mode, away)
        assert ok.all(), (mode, family, step, dict(zip(ru.CHECKS, (~ok).sum(0))))
        seen += len(tr)
        if mode == "TOWARD":
            assert np.allclose(m["o"][tr.entry] * (1 + tr.side * tr.tp_dist), q["target"][np.searchsorted(q["id"], tr.signal)])
            assert (tr.net[tr.reason == engine.TP] >= .01 - 1e-9).all()
    assert seen > 500
    q = sig["TOWARD", "POC_1M", 0]
    tr = ru.simulate(m, q, np.arange(len(q["fill"])), "TOWARD", atr)
    column = ru.CHECKS.index
    failed = lambda bad: set(np.array(ru.CHECKS)[(~ru.verify(m, q, bad, "TOWARD", .015)).any(0)])                     # noqa: E731
    assert "fill_is_next_open" in failed(replace(tr, entry=tr.entry + 1))
    assert "exit_matches_prices" in failed(replace(tr, exit=np.minimum(tr.exit + 1, len(m["t"]) - 1)))
    assert "result_adds_up" in failed(replace(tr, net=tr.net + .001))
    touched = dict(q, start=q["start"] - 2)                      # a target whose own candle counts as a touch
    assert not ru.verify(m, touched, tr, "TOWARD", .015)[:, column("target_untouched")].all()


def test_filters_labels_and_statistics(world):
    m, sig, atr = world
    q = sig["TOWARD", "POC_1M", 0]
    q["x"].update({k: np.full(len(q["fill"]), np.nan) for k in ("imbalance", "eaten_front", "pulled_front", "front_left", "wall_back")})
    for name, rule in ru.FILTERS.items():
        if rule:
            with np.errstate(invalid="ignore"):
                assert np.asarray(rule(q["x"])).shape == q["fill"].shape
        for family in ru.FAMILIES:
            assert len(ru.label(f"UR_{family}_BOUNCE_{name}", "BASE")) <= 40
    ids = np.concatenate([v["id"] for v in sig.values()])
    assert len(np.unique(ids)) == len(ids)
    rows = ru.entry_statistics(m, {("TOWARD", "POC_1M", 0): q}, atr)
    hours = [r for r in rows if r["feature"] == "hour"]
    assert len(hours) == 5 and all(0 <= r["q"] <= 1 for r in rows)
    assert all(r["feature"] != "imbalance" for r in rows)
