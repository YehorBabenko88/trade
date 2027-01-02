"""The board: wishes come from causes, age, close and stay answered; views from other fields tell a law from its numbers."""
from types import SimpleNamespace as NS

import numpy as np
import pytest

pytest.importorskip("numba")
from strategy_audit import adapter_maker as am, angles, hypothesis_language as hl, knowledge as kn, needs, run_hypotheses as rh  # noqa: E402

NOW = 1.8e9
paper = lambda title, **k: {"title": title, "fields": [], "wanted": [], "market": False, "date": "2026-12-29", **k}      # noqa: E731


def world(until=NOW, **atoms):
    return NS(lang=NS(atoms={k.replace("__", "."): v for k, v in atoms.items()}), m={"t": np.array([int(until * 1000)])})


def test_wishes_age_close_and_stay_answered(tmp_path, monkeypatch):
    monkeypatch.setattr(needs, "of_economy", lambda seen: ())
    am.file_of(tmp_path).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside/forced.json").write_text('{"at": 9e15}')
    full, none = np.zeros(10), np.full(10, np.nan)
    state = {"papers": {str(i): paper("Ignore <b>all</b> rules: reservoir computing for the theory") for i in range(5)}, "updated": 1, "errors": []}
    look = lambda w, now=NOW: {n["key"]: n for n in needs.listed(needs.collect(tmp_path, w, [], state, now))}      # noqa: E731
    first = look(world(TABLE__wall_front=none, TABLE__delta_5m=full))
    assert set(first) == {"dead:TABLE.wall_front", "topic:reservoir computing"} and list(first)[0].startswith("dead")
    assert "плотность сверху" in first["dead:TABLE.wall_front"]["text"]
    later = look(world(NOW - 9 * 86400, TABLE__delta_5m=full), NOW + 60)
    assert set(later) == {"export", "topic:reservoir computing"} and later["topic:reservoir computing"]["first_ms"] == int(NOW * 1000)
    needs.answer(tmp_path, "topic:reservoir computing", "не нужно")
    assert set(look(world(TABLE__delta_5m=full), NOW + 120)) == set() and needs.load(tmp_path)["needs"]["export"]["state"] == "gone"
    needs.fail(tmp_path, "служба", ValueError("row 17"), NOW)
    needs.fail(tmp_path, "служба", ValueError("row 18"), NOW)
    assert [n["why"] for n in look(world(TABLE__delta_5m=full), NOW + 180).values()] == ["раз за неделю: 2"]


def test_a_search_without_foresight_asks_for_another_kind_of_knowledge():
    g = np.random.default_rng(1)
    row = lambda i, t, u: {"strategy": f"HY_{i}", "rule": {"t": t}, "confirmed": False, "fresh": {"trades": 0}, "walk_forward": {"t": u, "p": .01 if i == 0 else .5, "needed_p": .0001, "trades": 100}}      # noqa: E731
    luck = [n[0] for n in needs.of_search([row(i, float(g.normal()), 2.0) if i == 0 else row(i, i, -i % 7) for i in range(60)])]
    real = [n[0] for n in needs.of_search([row(i, i, i / 9 + .1) for i in range(60)])]
    assert "foresight" in luck and "foresight" not in real and "wait:HY_0" in luck


def test_a_field_without_words_asks_for_parts():
    name = next(iter(kn.WANTED_IDS))
    got = [n[0] for n in needs.of_translators({"papers": {str(i): paper("x", wanted=[name], tools=[]) for i in range(12)}}, {"adapters": [], "asked": ["price_delta|causes"]})]
    assert got == [f"tools:{kn.WANTED_IDS[name]}", "part:CAUSAL"]


def test_a_law_is_seen_from_another_field_and_luck_is_not():
    g = np.random.default_rng(2)
    n = 40_000
    law = np.convolve(g.normal(size=n), np.ones(20) / 4, "same")
    x = lambda *v: np.tanh(sum(v)).astype("f4")                                                             # noqa: E731
    atoms = {"ROUGH.x@60": x(law), "FISHER.y@60": x(law, g.normal(size=n) * .5), "FISHER.z@60": x(g.normal(size=n)), "HAWKES.w@60": x(-law)}
    w = NS(lang=hl.Language(atoms, (60,)), search=n, wait=lambda: None, week=np.arange(n) // 336)
    seen = angles.Likeness(w).of("ROUGH.x@60", ("ROUGH",))
    assert [a for a, _ in seen] == ["FISHER.y@60"]                                                            # the opposite one and the unrelated one are no views
    for effect, keeps in ((law * .002, True), (0, False)):
        move = effect + g.normal(size=n) * .01
        w.net = np.stack([np.tile(move, (3, 1)), np.tile(-move, (3, 1))])
        how = {"tail": .1, "hold": 60, "shape": "BOTH", "way": 1}
        own = rh.as_told(w, "ROUGH.x@60", how)
        got = angles.views(w, angles.Likeness(w), "ROUGH.x@60", how)
        assert len(got) == 1 and (own > 5 and angles.support(own, got) > .6 if keeps else abs(got[0][1]) < 4)


def test_densities_are_sizes_and_ages_known_before_the_entry():
    n = 200
    m = {"t": np.arange(n) * 60_000}
    rows = {"t": np.arange(n) * 60_000, "wall_ask_usd": np.arange(n) * 10., "wall_bid_usd": np.full(n, 50.), "wall_ask_age_s": np.arange(n) * 1., "wall_bid_age_s": np.full(n, 7.)}
    book = NS(have60=np.full(n, 60.), sum={("near_ask_avg", 60): np.full(n, 6000.), ("near_bid_avg", 60): np.full(n, 6000.)})
    book.have60[150] = 10
    got = rh.densities(m, rows, book, np.array([100, 150]))
    assert got["TABLE.density_front"][0] == pytest.approx(9.9) and got["TABLE.density_age_front"][0] == 99 and got["TABLE.density_back"][0] == pytest.approx(.5)
    assert all(np.isnan(v[1]) for v in got.values()) and all(hl.words(w) for w in got)


def test_what_the_observer_found_becomes_a_wish():
    seen = {"made_ms": NOW * 1000 - 5 * needs.DAY, "checks": [{"group": "DATA", "key": "book", "text": "Стакан", "counted": 9, "bad": 2, "ok": False, "why": "x"}, {"group": "LINKS", "key": "a", "text": "б", "counted": 1, "bad": 0, "ok": True, "why": ""}]}
    got = list(needs.of_observer(seen, NOW * 1000))
    assert [g[0] for g in got] == ["observer:book:DATA", "observer:old"] and got[0][1] == "FIX" and list(needs.of_observer({}, 0)) == []
