"""Search of entry conditions: finds an embedded effect out of sample, finds nothing in noise, never looks ahead."""
import json
import sys
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))

from strategy_audit import conditions as cs, data, levels as lv, run_conditions  # noqa: E402

T0 = 1_700_006_400_000 // data.DAY * data.DAY


def trade_set(n=3000, days=400, seed=0):
    r = np.random.default_rng(seed)
    entry = np.sort(T0 + r.integers(0, days * data.DAY, n))
    exit_ = entry + r.integers(10, 600, n) * data.MIN
    feats = {"delta_15m": r.normal(0, .2, n), "volume_z": r.normal(0, 1, n), "tape_speed_x": r.lognormal(0, .5, n),
             "oi_change_60m": r.normal(0, .01, n), "session": r.integers(0, 4, n).astype("f8"),
             "regime_vol": r.integers(0, 3, n).astype("f8"), "funding_paid": r.normal(0, 1e-4, n),
             "book_imbalance": np.full(n, np.nan)}
    return entry, exit_, feats, r


def cfg(**kw):
    return cs.Config(**{**dict(runs=200, select=6, beam=8), **kw})


def test_an_embedded_effect_is_found_out_of_sample():
    entry, exit_, f, r = trade_set()
    high = f["delta_15m"] > np.quantile(f["delta_15m"], 2 / 3)
    net = np.where(high, .004, -.003) + r.normal(0, .006, len(entry))
    rec = cs.search(cs.TradeSet(entry, exit_, net), f, cfg())
    good = [x for x in rec["positive"] if x["passes"]]
    assert good, rec["positive"][:3]
    assert all("delta_15m" in x["key"] for x in good)
    assert rec["walk_forward_positive"]["net_bps"] > 0
    assert rec["verdict"] == "возможно прибыльная комбинация"
    assert rec["holdout"][good[0]["key"]]["net_bps"] > 0          # the sealed span agrees
    # the losers are found too: low delta is where losses concentrate
    bad = [x for x in rec["negative"] if x["passes"]]
    assert bad and all("delta_15m" in x["key"] for x in bad)
    assert rec["features"]["book_imbalance"]["mark"] == cs.NO_DATA
    top = rec["profile"][0]
    assert top["feature"] == "delta_15m" and top["auc"] > .6 and top["same_sign_halves"]


@pytest.mark.parametrize("seed,mean", [(1, -.0005), (2, 0.0), (3, -.001), (4, .0002)])
def test_noise_gives_nothing_after_the_correction(seed, mean):
    entry, exit_, f, r = trade_set(seed=seed)
    net = r.normal(mean, .008, len(entry))
    rec = cs.search(cs.TradeSet(entry, exit_, net), f, cfg(seed=seed))
    assert rec["conditions_tested"] > 200
    assert not [x for x in rec["positive"] if x["passes"]]
    assert not [x for x in rec["negative"] if x["passes"]]
    assert "holdout" not in rec                           # nothing won: the sealed span stays closed
    assert rec["verdict"] != "возможно прибыльная комбинация"
    assert any("Прибыльной комбинации не найдено" in s for s in rec["summary"])


def test_an_in_sample_only_effect_is_not_reported():
    """The effect lives only in the first half: chosen in training, it fails out of sample."""
    entry, exit_, f, r = trade_set(seed=7)
    early = entry < T0 + 150 * data.DAY
    net = np.where(early & (f["volume_z"] > .5), .006, -.001) + r.normal(0, .006, len(entry))
    rec = cs.search(cs.TradeSet(entry, exit_, net), f, cfg())
    assert not [x for x in rec["positive"] if x["passes"] and "volume_z" in x["key"]]


def test_the_sealed_span_chooses_nothing():
    entry, exit_, f, r = trade_set(seed=5)
    net = r.normal(-.0005, .008, len(entry))
    sealed, _ = cs.spans(entry, cs.Config())
    a = cs.search(cs.TradeSet(entry, exit_, net), f, cfg())
    net2 = np.where(entry >= sealed, net + .05 * (f["delta_15m"] > 0), net)
    b = cs.search(cs.TradeSet(entry, exit_, net2), f, cfg())
    strip = lambda rec: json.dumps({k: rec[k] for k in ("positive", "negative", "folds", "walk_forward_positive")}, default=str)  # noqa: E731
    assert strip(a) == strip(b)


def test_losses_are_found_beside_a_rare_category():
    """A category with fewer trades than the minimum must not stop the downward search."""
    entry, exit_, f, r = trade_set(seed=11)
    f["rare"] = np.where(np.arange(len(entry)) % 400 == 0, 1.0, 0.0)
    low = f["delta_15m"] < np.quantile(f["delta_15m"], 1 / 3)
    net = np.where(low, -.006, .0) + r.normal(0, .006, len(entry))
    rec = cs.search(cs.TradeSet(entry, exit_, net), f, cfg(), categorical=cs.CATEGORICAL | {"rare"})
    bad = [x for x in rec["negative"] if x["passes"]]
    assert bad and all("delta_15m" in x["key"] for x in bad)


def test_folds_hold_equal_numbers_of_trades():
    r = np.random.default_rng(0)
    entry = np.sort(np.r_[T0 + r.integers(0, 10 * data.DAY, 50), T0 + 200 * data.DAY + r.integers(0, 100 * data.DAY, 2000)])
    sealed, folds = cs.spans(entry, cs.Config())
    counts = [((entry >= lo) & (entry < hi)).sum() for lo, hi in folds]
    assert min(counts) > 300 and (entry >= sealed).mean() == pytest.approx(.2, abs=.01)


def test_folds_purge_and_embargo():
    entry, exit_, f, r = trade_set(seed=3)
    c = cs.Config(embargo_ms=3 * data.DAY)
    sealed, folds = cs.spans(entry, c)
    assert len(folds) == c.folds and folds[-1][1] == sealed
    tr = cs.TradeSet(entry, exit_, np.zeros(len(entry)))
    for lo, hi in folds:
        train = cs.training(tr, lo, c.embargo_ms)
        assert (exit_[train] < lo - c.embargo_ms).all()
        assert not (train & (entry >= lo)).any()
        late = (entry < lo) & (exit_ >= lo - c.embargo_ms)
        assert not (train & late).any()
    # a long trade that started before the span but ended inside the embargo is purged
    tr2 = cs.TradeSet(np.array([folds[0][0] - 5 * data.DAY]), np.array([folds[0][0] - data.DAY]), np.zeros(1))
    assert not cs.training(tr2, folds[0][0], c.embargo_ms).any()


def test_bins_come_from_the_training_rows_only():
    entry, exit_, f, r = trade_set(seed=4)
    train = entry < T0 + 200 * data.DAY
    a = cs.predicates(f, train, 30)
    g = {k: np.where(train, v, v * 100 + 5) for k, v in f.items()}
    b = cs.predicates(g, train, 30)
    assert [(p.label, p.lo, p.hi, p.eq) for p in a] == [(p.label, p.lo, p.hi, p.eq) for p in b]
    edges = np.quantile(f["volume_z"][train], (1 / 3, 2 / 3))
    t3 = next(p for p in a if p.label == "volume_z T3/3")
    assert t3.lo == pytest.approx(edges[1])
    assert not [p for p in a if p.feature == "book_imbalance"]        # no data: no condition


def market(days=40, seed=5):
    n = days * 1440
    r = np.random.default_rng(seed)
    c = 40_000 * np.exp(np.cumsum(r.normal(0, 6e-4, n)))
    o = np.r_[c[0], c[:-1]]
    v = r.lognormal(0, 1, n)
    buy = v * r.uniform(.2, .8, n)
    fund = np.full(n, np.nan)
    t = T0 + np.arange(n) * data.MIN
    fund[t % (8 * 3_600_000) == 0] = r.normal(1e-4, 1e-4, (t % (8 * 3_600_000) == 0).sum())
    return {"t": t, "o": o, "h": np.maximum(o, c) * (1 + r.random(n) * 3e-4), "l": np.minimum(o, c) * (1 - r.random(n) * 3e-4),
            "c": c, "v": v, "buy": buy, "sell": v - buy, "n": np.ceil(v * 50), "funding": fund,
            "oi": 1e5 * np.exp(np.cumsum(r.normal(0, 1e-4, n))), "lsr": 1 + r.normal(0, .1, n), "basis": r.normal(0, 1e-4, n)}


def test_features_use_only_rows_before_the_fill():
    m = market()
    r = np.random.default_rng(9)
    fill = np.sort(r.integers(2000, len(m["t"]) - 10, 400))
    side = r.choice([-1, 1], len(fill))
    cut = int(fill[250])
    later = {k: v.copy() for k, v in m.items()}
    for k in ("o", "h", "l", "c", "v", "buy", "sell", "n", "oi", "lsr", "basis"):
        later[k][cut:] = later[k][cut:] * r.uniform(.5, 1.5, len(m["t"]) - cut)
    later["h"] = np.maximum.reduce([later["h"], later["o"], later["c"]])
    later["l"] = np.minimum.reduce([later["l"], later["o"], later["c"]])
    later["funding"][cut:] = later["funding"][cut:] + 1e-3
    got = []
    for mm in (m, later):
        b = data.resample(mm, 15)
        ctx = cs.Context(mm, levels=lv.Levels(mm))
        got.append(ctx.at(fill, side, bars=b, bar=cs.closed_bar(b, fill)))
    early = fill <= cut
    assert early.sum() >= 250
    assert set(got[0]) == set(got[1])
    changed = 0
    for k in got[0]:
        a, b = got[0][k], got[1][k]
        assert np.allclose(a[early], b[early], equal_nan=True, rtol=1e-9, atol=0), k
        changed += not np.allclose(a[~early], b[~early], equal_nan=True)
    assert changed >= 10                                   # the check can see a change
    x = got[0]
    assert np.isfinite(x["room_to_swing_1h"]).any() and np.isfinite(x["pin_bar"]).all()
    assert np.isnan(x["book_imbalance"]).all() and np.isnan(x["large_share"]).all()


def test_features_are_signed_to_the_trade():
    m = market(10)
    m["buy"][5000:5015], m["sell"][5000:5015] = 10.0, 0.0
    x = cs.Context(m).at(np.array([5015, 5015]), np.array([1, -1]))
    assert x["delta_15m"][0] == pytest.approx(1.0) and x["delta_15m"][1] == pytest.approx(-1.0)
    assert x["side"].tolist() == [1, -1]


def test_resumption(tmp_path, monkeypatch):
    calls = []

    def fake(name, fail=False):
        def run():
            calls.append(name)
            if fail:
                raise RuntimeError("interrupted")
            entry, exit_, f, r = trade_set(n=400, seed=len(calls))
            return cs.TradeSet(entry, exit_, r.normal(0, .01, 400)), f, {}
        return run
    out = tmp_path / "conditions"
    jobs = {"A": fake("A"), "B": fake("B", True), "C": fake("C")}
    with pytest.raises(RuntimeError):
        run_conditions.run_all(jobs, out, cfg(runs=20))
    assert (out / "A.json").exists() and not (out / "B.json").exists()
    calls.clear()
    jobs["B"] = fake("B")
    done = run_conditions.run_all(jobs, out, cfg(runs=20))
    assert calls == ["B", "C"]                            # A was not computed again
    assert set(done) == {"A", "B", "C"}
    assert json.loads((out / "B.json").read_text(encoding="utf-8"))["strategy"] == "B"
    from strategy_audit import condition_report
    text = condition_report.render(done, (), cfg())
    assert "## Сводка" in text and "| B |" in text and "Прибыльной комбинации не найдено" in text


def test_the_report_describes_the_run_it_belongs_to():
    """The committed report said "this run is the Bybit cache, no order book" even when it was made from the store."""
    from types import SimpleNamespace
    from strategy_audit import condition_report

    def text(source):
        mk = SimpleNamespace(name="BTCUSDT", m={"t": np.array([T0, T0 + data.MIN])}, sources={"oi": source})
        return condition_report.render({}, [mk], cfg())
    cache, store = text(cs.PROXY), text("есть")
    assert "кэш минут Bybit" in cache and "стакана и доли крупных сделок нет" in cache
    assert "Bybit" not in store.split("## Запуск на полной истории")[1].replace("run_", "") and "стакана и доли" not in store
    assert "Стакан есть только с начала его архива" in store and "Стакан есть только" not in cache
    assert "Один инструмент" in store


def test_a_run_without_source_marks_says_so():
    """A run made from the store has no sources.json: the line ended with "источники: " and nothing after it."""
    from types import SimpleNamespace
    from strategy_audit import condition_report
    mk = SimpleNamespace(name="BTCUSDT", m={"t": np.array([T0, T0 + data.MIN])}, sources={})
    assert "источники: все — биржа стратегии\n" in condition_report.render({}, [mk], cfg())


def test_a_market_can_be_named_apart_from_its_directory(tmp_path):
    """On a machine whose directory is called "research" the report named the market "research"."""
    (tmp_path / "research").mkdir()
    np.savez(tmp_path / "research" / "minutes.npz", **market(5, seed=3))
    assert run_conditions.Market(tmp_path / "research").name == "research"
    assert run_conditions.Market(tmp_path / "research", "BTCUSDT").name == "BTCUSDT"


def test_every_strategy_enters_as_its_rules_say(tmp_path):
    m = market(30, seed=8)
    (tmp_path / "X").mkdir()
    np.savez(tmp_path / "X" / "minutes.npz", **m)
    mk = run_conditions.Market(tmp_path / "X")
    jobs = run_conditions.strategies([mk], ["15m"], ["swing_15m", "period_1h"])
    assert {"SWEEP_RECLAIM/15m", "LEVEL_BREAKOUT/swing_15m", "LEVEL_RETEST/all", "LEVEL_BOUNCE/period_1h"} <= set(jobs)
    seen = 0
    for name in ("SWEEP_RECLAIM/15m", "VOL_EXPANSION_CONTINUATION/15m", "LEVEL_BREAKOUT/swing_15m", "LEVEL_FALSE_BREAKOUT/all"):
        got = jobs[name]()
        if got is None:
            continue
        trades, X, meta = got
        seen += 1
        assert len(trades) == len(X["delta_15m"])
        for k, v in meta["checks"].items():
            if k in ("fill_after_signal", "stop_on_its_side", "close_on_the_trade_side", "level_exists"):
                assert v == 1.0, (name, k, v)
        if name.startswith("LEVEL"):
            assert np.isfinite(X["level_touches"]).all() and set(np.unique(X["level_tf"])) <= {15.0, 60.0}
    assert seen >= 3


def test_a_family_without_events_does_not_stop_the_levels():
    m = market(3, seed=2)
    L = lv.Levels(m)
    assert len(L.events["period_1w"]["t"]) == 0 and len(L.events["swing_15m"]["t"]) > 0
    assert run_conditions.level(type("M", (), {"m": m, "L": L, "name": "X"})(), "period_1w", lv.BREAK) is None


def test_the_audit_document_gets_conditions_regimes_and_entry_violations(tmp_path):
    from strategy_audit import report
    found = {"key": "delta_15m=T3", "passes": True, "trades": 400, "net_bps": 12.0, "net_ci": [3.0, 20.0], "stability": 1.0}
    lost = {"key": "session=Азия", "passes": True, "trades": 300, "net_bps": -30.0}
    weak = {"key": "weekday=1", "passes": False, "trades": 300, "net_bps": -99.0}
    rec = {"strategy": "GOOD", "verdict": "возможно прибыльная комбинация", "base_oos": {"trades": 1000, "net_bps": -5.0}, "positive": [found],
           "negative": [lost, weak], "holdout": {"delta_15m=T3": {"trades": 40, "net_bps": 7.0}}, "regimes": {"regime_vol": {"низкая": {"trades": 9, "net_bps": 1.5}}}}
    bad = {**rec, "strategy": "BAD", "positive": [{**found, "passes": False}], "negative": [weak], "holdout": {}, "regimes": {}}
    (tmp_path / "conditions").mkdir()
    for r in (rec, bad):
        (tmp_path / "conditions" / f"{r['strategy']}.json").write_text(json.dumps(r), encoding="utf-8")
    one = {"policy": False, "fail": 0, "unknown": 0}
    checked = {"strategies": [{"strategy": "S", "entries": 1200, "conditions": [
        {**one, "condition": "delta_sign", "fail": 3}, {**one, "condition": "wall_present", "unknown": 7}, {**one, "condition": "min_stop", "policy": True, "fail": 5}]},
        {"strategy": "EMPTY", "entries": 0, "conditions": []}]}
    (tmp_path / "guards" / "BTCUSDT").mkdir(parents=True)
    (tmp_path / "guards" / "BTCUSDT" / "entry-guards.json").write_text(json.dumps(checked), encoding="utf-8")
    doc = tmp_path / "doc.md"
    doc.write_text("".join(f"<!-- {n} -->\n<!-- /{n} -->\n" for n in ("conditions", "condition-regimes", "guards")), encoding="utf-8")
    report.main(tmp_path, doc)
    text = doc.read_text(encoding="utf-8")
    good, poor = (next(x for x in text.splitlines() if x.startswith(f"| `{n}` | 1 000")) for n in ("GOOD", "BAD"))
    assert "`session=Азия` −30,0" in good and "weekday" not in good and "| да | +7,0 (40) |" in good
    assert "| нет | `delta_15m=T3`" in poor and "| нет | — |" in poor
    assert "низкая: +1,5 (9)" in text
    assert "| `S` | 1 200 | `delta_sign` 3 | `min_stop` 5 | `wall_present` 7 |" in text and "EMPTY" not in text
