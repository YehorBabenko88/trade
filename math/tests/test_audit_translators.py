"""Translators the engine makes by itself: parts keep their meaning, the exam is strict, no word knows the future."""
import json

import numpy as np
import pytest

pytest.importorskip("numba")
from strategy_audit import adapter_maker as am, adapter_parts as ap, hypothesis_language as hl, hypothesis_spaces as hs, knowledge as kn  # noqa: E402

G = np.random.default_rng(5)
one = lambda *rows: np.array([rows], "f8")                                                                  # noqa: E731


@pytest.fixture(autouse=True)
def plain_language(monkeypatch):
    monkeypatch.setattr(hl, "FIELD_WORDS", dict(hl.FIELD_WORDS))
    monkeypatch.setattr(hl, "OUTPUT_WORDS", dict(hl.OUTPUT_WORDS))


@pytest.fixture(scope="module")
def exam():
    real = np.concatenate([am.chance(300, 1), am.law("storms", 300, 2)])
    return am.Exam(real, {"MARKET.sum": real[:, :, hs.MOVE].sum(1)})


def test_games_have_their_values():
    assert ap.game(one([1, -1, 0], [-1, 1, 0], [0, 0, 0]))[0] == pytest.approx(0, abs=.05)
    assert ap.game(one([3, 1, 2], [0, -1, 5], [-2, 0, 1]))[0] == pytest.approx(1, abs=.05)                    # a saddle point
    assert ap.game(one([2, -1, 9], [-1, 1, 9], [-9, -9, 9]))[0] == pytest.approx(.2, abs=.05)                  # 1/5 with mixed play


def test_a_tree_is_hyperbolic_and_a_circle_is_not():
    n = ap.THIN
    leg = G.random(n) + .1
    star = leg[:, None] + leg[None] - 2 * np.diag(leg)
    k = np.abs(np.arange(n)[:, None] - np.arange(n)[None])
    assert ap.hyperbolic(star[None])[0] == pytest.approx(0, abs=1e-9)
    assert ap.hyperbolic(np.minimum(k, n - k)[None].astype("f8"))[0] > .1


def test_holonomy_is_a_rotation_and_commuting_matrices_commute():
    r = ap.holonomy(G.normal(size=(6, 96, 4)))
    assert r @ r.transpose(0, 2, 1) == pytest.approx(np.broadcast_to(np.eye(3), (6, 3, 3)), abs=1e-9) and np.linalg.det(r) == pytest.approx(np.ones(6))
    assert np.abs(ap.commutator(r)).max() < 1e-9                                                             # normal
    assert np.abs(ap.commutator(one([0, 1], [0, 0]))).max() == 1


def test_waiting_and_uncertainty_have_a_price():
    stay, coin = np.eye(3)[None], np.full((1, 3, 3), 1 / 3)
    assert ap.snell(stay)[0] == pytest.approx(0) and ap.snell(coin)[0] > .3
    assert ap.backward(stay)[0] == pytest.approx(0) and ap.backward(coin)[0] < -.05


def test_quantum_states_action_and_scales():
    rho = ap.density(G.normal(size=(5, 96, 3)))
    assert np.trace(rho, axis1=1, axis2=2) == pytest.approx(np.ones(5)) and np.linalg.eigvalsh(ap.symmetric(rho)).min() > -1e-9
    a = np.linspace(0, 2 * np.pi, 97)
    turn = np.stack([np.diff(np.cos(a)), np.diff(np.sin(a))], 1)[None]
    assert ap.action(turn)[0, -1] > 1 and ap.action(turn[:, :, ::-1])[0, -1] == pytest.approx(-ap.action(turn)[0, -1])
    fast, slow = np.tile([1., -1.], 48)[None], np.repeat([1., -1., 1.], 32)[None]
    assert ap.levels(fast).argmax() == 0 and ap.levels(slow).max() == pytest.approx(0)
    assert ap.lempel_ziv(np.zeros((1, 96), "i8"))[0] < ap.lempel_ziv(G.integers(0, 3, (1, 96)))[0] / 5


def test_only_known_parts_that_fit_make_a_program():
    for bad in ("move|import os|last", "move|corner", "move|path", "nothing|last", "move", "price_delta|action|path|path|path|path|last"):
        with pytest.raises((ValueError, KeyError)):
            ap.parse(bad)
    every = ap.every(3)
    assert {f for p in every for f in ap.fields_of(p)} == set(kn.WANTED_IDS.values()) and len(kn.WANTED_IDS) == len(kn.WANTED)
    assert not set(kn.WANTED_IDS.values()) & set(hl.FIELD_WORDS)
    x = am.chance(7, 3)
    for p in G.choice(every, 150, False):
        with np.errstate(all="ignore"):
            try:
                whole = ap.run(p, x)
            except ValueError:                                                                               # a chain that shortens the window too much
                assert "sheaf" in p or "blocks" in p, p
                continue
            assert whole.shape == (7,) and np.isfinite(whole).all(), p
            assert ap.run(p, x[2:3]) == pytest.approx(whole[2:3], rel=1e-6, abs=1e-9), p                       # a window does not depend on its neighbours


def test_the_exam_takes_sense_and_refuses_the_rest(exam, monkeypatch):
    good = exam.ask("price_delta|causes")
    assert good["passed"] and "дельта опережает цену" in am.says(good["tells"])
    assert exam.ask("toda|corner")["why"] == "works" or exam.ask("price_delta|toda|corner")["why"] == "works"  # a constant
    known = am.Exam(exam.real, {"OLD.word": ap.run("price_delta|causes", exam.real)})
    assert known.ask("price_delta|causes") == {"passed": False, "why": "new", "like": "OLD.word"}
    fake = {"chaos": lambda x: np.sin(1e6 * x[:, :, 0].sum(1)), "blind": lambda x: x[:, 0, 6] + .3 * x[:, 5, 6]}
    monkeypatch.setattr(ap, "run", lambda text, x: fake[text](x))
    assert exam.ask("chaos")["why"] == "steady" and exam.ask("blind")["why"] == "sense"


def papers(directory):
    home = am.file_of(directory).parent
    home.mkdir(parents=True, exist_ok=True)
    p = dict(date="2026-12-29", categories=["math.OC"], market=False, fields=["ROUGH"], wanted=["Теория игр"], tools=["game"], title="A game")
    (home / "knowledge.json").write_text(json.dumps({"papers": {"1": p}, "tried": 0, "updated": 0, "errors": []}), encoding="utf-8")


class Toy:
    """A market whose windows are drawn beforehand; ``t`` are minutes."""

    def __init__(self, n=900):
        self.t = 1_600_000_000_000 + np.arange(n) * 60_000
        self.x = np.concatenate([am.chance(n - 300, 8), am.law("storms", 300, 9)])

    def windows(self, fill, width):
        return self.x[fill].copy(), np.ones(len(fill), bool)


def test_words_are_made_once_a_day_and_the_wanted_fields_come_first(tmp_path, monkeypatch):
    papers(tmp_path)
    monkeypatch.setattr(am, "TRIES", 12)
    assert am.order({"adapters": []}, kn.load(tmp_path), G)[0] == ("GAME", am.FIRST)
    monkeypatch.setattr(am, "order", lambda *a: [("GAME", 2), ("STOPPING", 2)])
    quiet, market = lambda *a, **k: None, Toy()
    state = am.make(tmp_path, np.arange(900), market, now=1e9, log=quiet)
    assert state["adapters"] and {a["field"] for a in state["adapters"]} <= {"GAME", "STOPPING"} and all(a["says"] for a in state["adapters"])
    assert am.make(tmp_path, np.arange(900), market, now=1e9 + 3600, log=quiet) == am.load(tmp_path)
    first = {a["word"]: a for a in state["adapters"]}
    monkeypatch.setattr(am, "CAP", 2)
    keep = state["adapters"][0]["word"]
    later = am.make(tmp_path, np.arange(900), market, used={keep}, now=2e9, log=quiet)
    now = {a["word"]: a for a in later["adapters"]}
    assert now[keep] == first[keep] and all(first[w] == a for w, a in now.items() if w in first)               # numbers are never given again
    am.register(later)
    assert hl.words(f"{keep}@60").startswith("[") and hl.field(f"{keep}@60") in ("GAME", "STOPPING")
    assert ("GAME", "ROUGH", 1) in kn.links(kn.load(tmp_path)) and kn.tools(kn.load(tmp_path), "GAME") == {"game": 1}


def test_a_word_does_not_know_the_future_and_misses_what_is_missing():
    market = am.Market.__new__(am.Market)
    rows = np.concatenate(list(am.chance(5, 4))).astype("f4")
    market.rows = {5: rows}
    fill = np.arange(400, 480, 20)
    before = am.values(market, ["price_delta|causes"], fill, 5, wait=lambda: None)[0]
    assert np.isnan(before[:4]).tolist() == [True] * 4                                                       # 96 windows of 5 minutes reach back 475 minutes
    fill = np.array([476, 478])
    before = am.values(market, ["price_delta|causes"], fill, 5, wait=lambda: None)[0]
    changed = rows.copy()
    changed[479:] = 99
    market.rows = {5: changed}
    assert np.isfinite(before).all() and am.values(market, ["price_delta|causes"], fill, 5, wait=lambda: None)[0] == pytest.approx(before)
    changed[:, hs.DELTA] = 0
    assert np.isnan(am.values(market, ["price_delta|causes"], fill, 5, wait=lambda: None)[0]).all()


def test_a_failure_leaves_the_engine_with_its_words(tmp_path, monkeypatch):
    papers(tmp_path)
    said = []
    monkeypatch.setattr(am, "Market", lambda *a: Toy(300))
    monkeypatch.setattr(am, "make", lambda *a, **k: 1 / 0)
    a = {"word": "GAME.a1", "field": "GAME", "program": "price_delta|payoffs|game", "says": "", "made_ms": 0}
    am.file_of(tmp_path).write_text(json.dumps({"adapters": [a], "next": 2, "tried": 0, "asked": [], "exams": {}}), encoding="utf-8")
    got = am.atoms(tmp_path, {"t": Toy(300).t}, np.arange(300), (5, 60), log=lambda *a, **k: said.append(a))
    assert set(got) == {"GAME.a1@5", "GAME.a1@60"} and "ERROR" in said[0][0] and am.used_words(["BIND(GAME.a1@5,ROUGH.x@60)"]) == {"GAME.a1", "ROUGH.x"}
