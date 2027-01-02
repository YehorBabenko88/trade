"""The automatic search: finds what was planted and nothing in luck, compares nothing twice, looks at nothing later than it may."""
import json
import os

import numpy as np
import pytest

pytest.importorskip("lightgbm")
from strategy_audit import auto_search as A, data, run_pairs as P, winners_losers as W  # noqa: E402

DAY = 86_400_000
START = A.SEARCH_END - 3 * 365 * DAY


class Flat:
    """Prices that do nothing: every exit but the own one brings a small loss with noise."""

    def result(self, e, fill, side, own):
        if e[0] == "OWN":
            return own[0].copy(), own[1]
        rng = np.random.default_rng(len(json.dumps(e)))
        return rng.normal(-.001, .01, len(fill)), np.asarray(fill)


def world(effect, n=9000, seed=1, words=("a", "b"), after=None):
    """One method over six years; with a high word "a" and a high parameter "p" it earns ``effect`` more (``after``: only from that time on)."""
    rng, w = np.random.default_rng(seed), A.World.__new__(A.World)
    enter = np.sort(rng.integers(START, A.CHECK_END + 200 * DAY, n)) // data.MIN * data.MIN
    enter = np.unique(enter)
    n = len(enter)
    t = np.arange(START - DAY, A.CHECK_END + 260 * DAY, data.MIN)
    fill = np.searchsorted(t, enter)
    side = np.where(rng.random(n) < .5, 1, -1)
    p = rng.normal(size=n).astype("f4")
    when = np.arange(START - DAY, t[-1], 1_800_000)
    w.words = {k: (when, rng.uniform(-1, 1, len(when)).astype("f4")) for k in words}
    v = w.words["a"][1][np.searchsorted(when, enter, side="right") - 1]
    hit = (v > .6) & (p > .85) & (enter >= (after or 0))
    net = rng.normal(-.001, .01, n) + effect * hit
    key = fill * 2 + (side > 0)
    w.m, w.last, w.prices, w.inputs, w.tables, w.edges = {"t": t}, int(t[-1]), Flat(), ["p"], [(key, p[:, None])], {}
    w.methods = {"S": {"source": ("s", "1.0"), "fill": fill, "side": side, "enter": enter, "leave": enter + 3_600_000, "net": net, "variant": np.zeros(n, "i8"), "id": np.arange(n)}}
    w.conditions = ["p", *words, *(f"{x}*" for x in words)]
    return w


def state_of(w, exits=(("OWN",),)):
    return {"conditions": list(w.conditions), "exits": [list(e) for e in exits], "methods": {}, "luck": {}, "campaigns": [], "done": None, "failed": 0, "few": 0}


def look(w, state, moved=False, memory=None):
    memory = memory or A.fresh_memory("x")
    return A.Method(w, "S", memory, state, moved).look(), memory


def test_a_planted_combination_is_found_and_luck_has_nothing_like_it():
    w = world(.02)
    s = state_of(w)
    _, mem = look(w, s)
    _, luck = look(w, s, moved=True)
    score, t, e, given, n = mem["best"][0]
    assert e == ["OWN"] and {(s["conditions"][c[0]], c[1]) for c in given[:2]} >= {("a", 5), ("p", 5)} and t > 6
    assert score == pytest.approx(t - A.PRICE * len(given), abs=.002) and score > 2 * max((b[0] for b in luck["best"]), default=0)
    assert all(len(c) == 3 and len(c[2]) == W.FIFTHS - 1 for c in given)
    s["methods"]["S"], s["luck"]["S"] = mem, luck
    new = A.candidates(w, s, [])
    assert new[0]["score"] > new[0]["bar"] and A.candidates(w, s, new) == []           # the same moments under another name are no second find
    one = {**new[0], "made_ms": w.last}
    got = A.judged(w, one)
    assert got["check"]["p"] < A.needed(1) and got["check"]["net_bps"] > 60 and got["sealed"]["trades"] > 0 and got["fresh"] == {"trades": 0}


def test_original_exit_must_be_known_before_the_period_boundary():
    w = world(0)
    row = w.methods["S"]
    a = np.flatnonzero(row["enter"] < A.SEARCH_END - A.HORIZON - A.GAP)[-1]
    b = np.flatnonzero((row["enter"] >= A.SEARCH_END) & (row["enter"] < A.CHECK_END - A.HORIZON - A.GAP))[-1]
    row["leave"][[a, b]] = A.SEARCH_END + DAY, A.CHECK_END + DAY
    own = ("OWN",)
    scan = A.Method(w, "S", A.fresh_memory("x"), state_of(w), False)
    assert np.isnan(scan.result(own)[np.where(scan.r["at"] == a)[0][0]])
    kept, _, _ = A.chosen(w, "S", own, [], A.SEARCH_END, A.CHECK_END - A.HORIZON - A.GAP, A.CHECK_END - A.GAP)
    assert b not in kept["at"]


def test_every_kind_of_exit_is_measured_against_its_own_luck():
    find = lambda score, e: [score, score, e, [], 100]                            # noqa: E731
    s = {"methods": {"A": {"best": [find(12, ["LIQ", .01]), find(4, ["TRAIL", .01])]}, "B": {"best": [find(9, ["PAIR", .01])]}, "C": {"best": [find(10, ["OWN"])]}},
         "luck": {"A": {"best": [find(13, ["LIQ", .02])]}, "B": {"best": [find(6, ["PAIR", .02]), find(5, ["TRAIL", .02])]}}}
    assert A.bars(s) == {"LIQ": 13, "PAIR": 6, "TRAIL": 5}
    assert [(name, limit) for times, _, name, limit in A.ranked(s) if times > 1] == [("B", 6)]       # C: luck has nothing of its kind, the highest bar holds
    assert A.nearest(s) == {"best": 9, "luck": 6}


def test_luck_gives_nothing_that_passes():
    passed = 0
    for seed in range(5):
        w = world(0, seed=seed)
        s = state_of(w)
        s["methods"]["S"], s["luck"]["S"] = look(w, s)[1], look(w, s, moved=True)[1]
        for one in A.candidates(w, s, []):
            passed += A.judged(w, {**one, "made_ms": w.last})["check"]["p"] <= A.needed(1)
    assert passed == 0


def test_nothing_is_compared_twice_and_a_new_word_costs_only_itself():
    w = world(.02, words=("a", "b", "c"))
    s = state_of(w)
    first, mem = look(w, s)
    again, _ = look(w, s, memory=mem)
    assert first > 20 and again == 0
    mem["upto"] = [1, len(s["conditions"])]
    assert A.finished(mem, s)
    s["conditions"].append("d")                                                 # a new word, unknown to the entries so far
    w.words["d"] = w.words["b"]
    assert not A.finished(mem, s)
    more, _ = look(w, s, memory=mem)
    assert 0 < more <= W.FIFTHS * len(mem["blocks"])
    # looking in two steps finds what one look finds
    _, once = look(w, s)
    assert once["best"][0][:2] == mem["best"][0][:2]


def test_the_search_does_not_see_the_later_years():
    a, b = world(.02), world(.02)
    late = b.methods["S"]["enter"] >= A.SEARCH_END - A.HORIZON - A.GAP
    b.methods["S"]["net"][late] = 5.0
    assert look(a, state_of(a))[1]["best"] == look(b, state_of(b))[1]["best"]
    only_late = world(.05, after=A.SEARCH_END)
    assert max((x[0] for x in look(only_late, state_of(only_late))[1]["best"]), default=0) < 4


def test_values_come_from_the_past():
    w = world(0)
    r = w.rows("S")
    x = w.values(r, ["p", "a", "a*"])
    when, v = w.words["a"]
    at = np.searchsorted(when, r["enter"], side="right") - 1
    assert (when[at] <= r["enter"]).all() and np.array_equal(x[:, 1], v[at]) and np.array_equal(x[:, 2], v[at] * r["side"]) and np.isfinite(x[:, 0]).all()
    w.words["a"] = (when[: len(when) // 2], v[: len(when) // 2])                # a word that ended is not carried on
    assert np.isnan(w.values(r, ["a"])[r["enter"] > when[len(when) // 2] + DAY]).all()


def test_t_of_the_weeks():
    rng = np.random.default_rng(4)
    week = np.sort(rng.integers(0, 100, 4000))
    y, c = rng.normal(.001, .01, 4000), rng.integers(0, W.FIFTHS + 1, (2, 4000)).astype("u1")
    t, n = A.tvalues(c, y, week, 100)
    for f in range(2):
        for piece in range(1, W.FIFTHS + 1):
            k = c[f] == piece
            x, half = np.bincount(week[k], y[k], 100), int(week[2000])
            assert n[f, piece] == k.sum()
            if x[:half].sum() > 0 and x[half:].sum() > 0:
                assert t[f, piece] == pytest.approx(x.mean() / x.std() * 10)
            else:
                assert t[f, piece] == -np.inf
    assert (t[:, 0] == -np.inf).all()


def test_exits():
    rng = np.random.default_rng(6)
    c = 100 * np.exp(np.cumsum(rng.normal(0, .002, 6000)))
    o = np.r_[c[0], c[:-1]]
    m = {"t": np.arange(6000) * data.MIN, "o": o, "h": np.maximum(o, c) * 1.0005, "l": np.minimum(o, c) * .9995, "c": c, "funding": np.full(6000, np.nan)}
    p = A.Prices(m)
    fill, side = np.array([10, 10, 500, 5998]), np.array([1, -1, 1, -1])
    for e in (("FIX", .01, .01, 240), ("FIX", 0, 0, 60), ("LIQ", .01, 25, 1440), ("TRAIL", .01, 1440), ("PAIR", .01, .005, 0, "BOTH")):
        y, last = p.result(e, fill, side, None)
        ok = np.isfinite(y)
        assert ok[:3].all() and (last[:3] > fill[:3]).all(), e
        assert (last[ok] <= 5999).all()
    y, last = p.result(("FIX", 0, 0, 60), fill, side, None)
    assert last[0] == 70 and y[0] == pytest.approx(m["c"][70] / m["o"][11] - 1 - P.MARKET * (1 + m["c"][70] / m["o"][11]), abs=1e-4)
    y, last = p.result(("TRAIL", .01, 1440), fill[:1], side[:1], None)
    _, j, left = p.closed(("TRAIL", .01, 1440), fill[:1], side[:1])                                     # the price shown is one the minute traded at
    assert j[0] == last[0] and m["l"][j[0]] <= left[0] <= m["h"][j[0]]
    best, j = m["o"][11], 11
    while m["l"][j] > best * .99:
        best, j = max(best, m["h"][j]), j + 1
    assert last[0] == j and y[0] == pytest.approx(min(best * .99, m["o"][j]) / m["o"][11] - 1 - P.MARKET * (1 + min(best * .99, m["o"][j]) / m["o"][11]))
    y, _ = p.result(("PAIR", .01, .005, 0, "BOTH"), fill[:2], side[:2], None)
    assert y[0] == y[1]                                                         # a pair has no side
    whole, _ = P.run(m, [15], ("MARKET", 0.0, .01, .005, 0, "BOTH"), cap=7 * A.DAYS)
    assert y[0] == whole[0, 2]                                                  # at the next quarter of an hour
    names = [json.dumps(e) for e in A.exits()]
    assert len(set(names)) == len(names) and all(tuple(x) != e for e in A.exits() for x in A.around(e))


def test_the_service_runs_only_when_something_is_new(tmp_path, monkeypatch):
    monkeypatch.delenv("POSTGRES_DSN", raising=False)
    w = world(.02)
    monkeypatch.setattr(A, "World", lambda directory: w)
    monkeypatch.setattr(A, "exits", lambda: [("OWN",), ("FIX", .01, .01, 240)])
    assert not A.due(tmp_path) and list(A.wishes(tmp_path)) == []
    np.savez(tmp_path / "winners-inputs.npz", key=np.zeros(1))
    assert A.due(tmp_path)
    assert not A.run(tmp_path, minutes=0, log=lambda *a, **k: None) and A.due(tmp_path)        # no time: goes on later
    assert A.run(tmp_path, log=lambda *a, **k: None) and not A.due(tmp_path) and not A.step(tmp_path)
    s, tests = A.load(tmp_path), A.tests_of(tmp_path)
    assert len(s["campaigns"]) == 1 and s["campaigns"][0]["finished"] and tests and tests[0]["name"] == "AS_001_01" and tests[0]["confirmed"]
    told = A.summary(s, tests)
    assert told["tried"] == told["campaigns"][0]["tried"] > 0 and told["confirmed"] >= 1 and told["nearest"][0]["method"] == "S"
    json.dumps(told, allow_nan=False)
    os.utime(tmp_path / "winners-inputs.npz", (1, 1))                           # files were written again, but nothing in them is new
    assert A.due(tmp_path) and A.run(tmp_path, log=lambda *a, **k: None)
    assert len(A.load(tmp_path)["campaigns"]) == 1 and A.tests_of(tmp_path) == tests
    w.words["z"] = w.words["b"]
    w.conditions = [*w.conditions, "z", "z*"]
    os.utime(tmp_path / "winners-inputs.npz", (2, 2))
    assert A.run(tmp_path, log=lambda *a, **k: None)
    s = A.load(tmp_path)
    assert len(s["campaigns"]) == 2 and s["campaigns"][1]["new"] == {"conditions": 2, "exits": 0, "methods": 0} and s["campaigns"][1]["tried"] < s["campaigns"][0]["tried"]
    assert A.needed(2) < A.needed(1)


def test_a_failure_waits(tmp_path):
    np.savez(tmp_path / "winners-inputs.npz", key=np.zeros(1))
    s = A.load(tmp_path)
    s["failed"] = 1000.0
    A.put(A.folder(tmp_path) / "state.json", s)
    assert not A.due(tmp_path, now=lambda: 1000.0 + A.FAILED - 1) and A.due(tmp_path, now=lambda: 1000.0 + A.FAILED)


def test_lots_of_earlier_entries_do_not_change_when_the_journal_grows():
    enter, side = np.sort(np.repeat(np.arange(1000), 3)), np.ones(3000, "i8")
    lot = lambda n: np.concatenate([k + a for k, a in ((W.by_lot(enter[:1500], side[:1500]), 0), (W.by_lot(enter[1500:n], side[1500:n]), 1500))])  # noqa: E731
    assert np.array_equal(lot(2400)[:500], lot(3000)[:500])


def test_pairs_are_simulated_once_and_only_their_end_again(tmp_path, monkeypatch):
    rng = np.random.default_rng(8)
    n = 12 * A.DAYS
    c = 100 * np.exp(np.cumsum(rng.normal(0, .0007, n)))
    o = np.r_[c[0], c[:-1]]
    whole = {"t": np.arange(n) * data.MIN, "o": o, "h": np.maximum(o, c), "l": np.minimum(o, c), "c": c, "funding": np.full(n, np.nan)}
    short = {k: v[:10 * A.DAYS] for k, v in whole.items()}
    e, asked, run = ("PAIR", .02, 0, 10, "BOTH"), [], P.run
    monkeypatch.setattr(P, "run", lambda m, starts, *a, **k: asked.append(len(starts)) or run(m, starts, *a, **k))
    A.Prices(short, tmp_path).pair(e)
    first = sum(asked)
    A.Prices(short, tmp_path).pair(e)
    again = sum(asked) - first
    net, last = A.Prices(whole, tmp_path).pair(e)
    fresh, end = A.Prices(whole).pair(e)
    assert first == 960 and again < first and np.array_equal(net, fresh, equal_nan=True) and np.array_equal(last, end)


def test_a_state_that_somebody_reads_is_replaced_a_moment_later(tmp_path, monkeypatch):
    real, calls = data.os.replace, []

    def busy(a, b):
        calls.append(a)
        if len(calls) < 3:
            raise PermissionError(5, "read by another process")
        real(a, b)
    monkeypatch.setattr(data.os, "replace", busy)
    monkeypatch.setattr(data.time, "sleep", lambda s: None)
    A.put(tmp_path / "state.json", {"a": 1})
    assert len(calls) == 3 and (tmp_path / "state.json").read_text(encoding="utf-8") == '{"a": 1}'


def test_a_journal_younger_than_the_table_of_parameters_gets_its_own():
    one = lambda source, fill: {"source": (source, "1.0"), "fill": np.array(fill), "side": np.ones(len(fill), "i8")}          # noqa: E731
    methods = {"CLOCK": one("clock", [5]), "OLD": one("old", [10, 20]), "NEW": one("phase_sphere", [20, 30])}
    assert A.wanted(methods, np.array([21, 41])).tolist() == [11, 61]


def test_rare_methods_of_a_journal_are_searched_together():
    def rare(n, source, seed, start=START):
        rng = np.random.default_rng(seed)
        enter = np.sort(rng.choice(np.arange(start, A.CHECK_END + 200 * DAY, 3_600_000), n, replace=False))
        return {"source": (source, "1.0"), "fill": np.arange(n), "side": np.ones(n, "i8"), "enter": enter, "leave": enter + 60_000, "net": np.zeros(n), "variant": np.zeros(n, "i8"),
                "variants": np.array(["A", "B"]), "id": np.arange(n)}
    methods = {"KNOWN_A": rare(260, "known_methods", 1), "KNOWN_B": rare(250, "known_methods", 2), "KNOWN_C": rare(5_000, "known_methods", 3), "SMC_X": rare(90, "smart_money", 4), "CLOCK": rare(9, "clock", 5)}
    methods["KNOWN_B"]["enter"][:3] = methods["KNOWN_A"]["enter"][:3]                                 # the same moments once
    got, used = A.pools(methods)
    assert list(got) == ["POOL_KNOWN"] and used == {"KNOWN_A", "KNOWN_B"}                              # one rare method alone is no pool
    q = got["POOL_KNOWN"]
    both = set(methods["KNOWN_A"]["enter"].tolist()) | set(methods["KNOWN_B"]["enter"].tolist())
    assert len(both) <= 507 and q["enter"].tolist() == sorted(both)
    later = {k: {**v, **{c: v[c][v["enter"] < A.CHECK_END] for c in ("fill", "side", "enter", "leave", "net", "variant", "id")}} for k, v in methods.items()}
    old, _ = A.pools(later)
    n = len(old["POOL_KNOWN"]["enter"])
    assert np.array_equal(old["POOL_KNOWN"]["id"], q["id"][:n])
    tiny = {"SMC_X": rare(40, "smart_money", 6), "SMC_Y": rare(50, "smart_money", 7)}
    assert A.pools(tiny) == ({}, set())                                                               # still too few together: they stay on the list of the board


def test_rare_formulas_of_one_round_are_searched_together():
    def formula(name, seed):
        enter = np.sort(np.random.default_rng(seed).choice(np.arange(START, A.SEARCH_END, 3_600_000), 130, replace=False))
        return {"source": ("math_hypotheses", "1.0"), "fill": np.arange(130), "side": np.ones(130, "i8"), "enter": enter, "leave": enter + 60_000, "net": np.zeros(130), "variant": np.zeros(130, "i8"),
                "variants": np.array([f"{name}_BASE"]), "id": np.arange(130)}
    methods = {f"MATH_{n}": formula(n, k) for k, n in enumerate(("HY_001_03", "HY_001_05", "HY_001_06", "HY_002_04"))}
    got, used = A.pools(methods)
    assert list(got) == ["POOL_MATH_001"] and len(used) == 3 and "MATH_HY_002_04" not in used
    q = got["POOL_MATH_001"]
    for k in range(0, len(q["enter"]), 17):                                                           # every entry still says which formula it is of
        whose = methods["MATH_" + q["variants"][q["variant"][k]].removesuffix("_BASE")]
        assert whose["enter"][q["id"][k]] == q["enter"][k]


def test_the_board_hears_why_the_search_failed(tmp_path, monkeypatch, capsys):
    import subprocess
    from strategy_audit import needs

    def broken(*a, **k):
        raise subprocess.CalledProcessError(1, "search", stderr="Traceback\nValueError: no such file\n")
    monkeypatch.setattr(A, "due", lambda d: True)
    monkeypatch.setattr(subprocess, "run", broken)
    assert A.step(tmp_path) and A.load(tmp_path)["failed"] > 0
    assert needs.load(tmp_path)["failures"][-1]["text"] == "RuntimeError: CalledProcessError: ValueError: no such file"
    assert "Traceback" in capsys.readouterr().err
