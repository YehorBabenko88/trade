"""The economy: what the offices send, from when a number counts as known, rules that cannot see the future, and papers of RePEc."""
import json
import re
import sys
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "math/scripts"), str(ROOT / "math/tests")]
pytest.importorskip("numba")
from strategy_audit import economy as ec, economy_methods as em, economy_words as ew, hypothesis_language as hl, knowledge as kn, known, needs, news_methods as nm, repec, run_known as rk  # noqa: E402
from strategy_audit.data import DAY, MIN  # noqa: E402
from test_audit_known import walk  # noqa: E402
from test_audit_news import T, X  # noqa: E402
from strategy_audit import gdelt  # noqa: E402

M = walk(600_000)
H = 3_600_000


def made(seed=5, days=900):
    """Random series of all offices that end with the minutes of ``M``."""
    rng, last = np.random.default_rng(seed), int(M["t"][-1]) // DAY
    day = np.array([d for d in range(last - days, last + 1) if (d + 3) % 7 < 5], "i8") * DAY                                    # Monday to Friday
    got = {}
    for n, (start, step) in {"y2": (4, .05), "y10": (4, .05), "r10": (2, .05), "vix": (60, .5), "euro": (1.1, .005), "tga": (800, 20), "parked": (500, 20), "held": (7000, 10)}.items():
        t = day[(day // DAY + 3) % 7 == 2] if n == "held" else day
        got |= {f"{n}_t": t, f"{n}_v": start + step * np.cumsum(rng.normal(size=len(t))) * (.2 if n == "vix" else 1)}
    got["meetings_t"] = day[::30] + 19 * H
    return got


@pytest.fixture
def eco(monkeypatch):
    e = ec.Economy(made())
    monkeypatch.setattr(em, "ECONOMY", e)
    monkeypatch.setattr(nm, "TABLE", nm.Table(T, X, list(gdelt.COLUMNS)))
    return e


def test_the_files_of_the_offices_are_read():
    nominal = b'Date,"1 Mo","2 Yr","10 Yr"\n12/31/2026,4.37,4.98,5.21\n12/30/2026,4.33,,5.06\n'
    (t, v), (_, w) = ec.treasury("x", ("2 Yr", "10 Yr"), [2026], lambda url: nominal, lambda s: None)
    assert v.tolist() == [4.98] and w.tolist() == [5.06, 5.21] and t[0] == ec.ms("2026-12-31")
    rows = [("2020-06-01", ec.ACCOUNTS[0], "1394436", "1"), ("2022-06-01", ec.ACCOUNTS[2], "null", "780575"), ("2022-06-01", "Total TGA Deposits (Table II)", "null", "5")]
    page = json.dumps({"data": [dict(zip(("record_date", "account_type", "close_today_bal", "open_today_bal"), r)) for r in rows], "meta": {"total-pages": 1}}).encode()
    assert ec.statement("x", lambda url: page)[1].tolist() == [1394.436, 780.575]
    ops = [{"operationDate": "2026-12-31", "operationType": k, "totalAmtAccepted": n} for k, n in (("Reverse Repo", 2e9), ("Reverse Repo", 1e9), ("Repo", 9e9))]
    assert ec.parked("a", "b", lambda url: json.dumps({"repo": {"operations": ops}}).encode())[1].tolist() == [3.0]


def test_only_decisions_known_before_are_taken():
    t = ec.decisions(["monetary20200315a.htm monetary20200129a.htm monetary20250822a.htm monetary20250917a.htm monetary20250917a1.htm"])
    assert [str(np.datetime64(int(x), "ms"))[:16] for x in t] == ["2020-01-29T19:00", "2025-09-17T18:00"]                       # 14:00 in New York, winter and summer


def test_one_silent_office_keeps_its_old_numbers(tmp_path):
    old = made()
    np.savez(tmp_path / "economy.npz", **old, failed=np.array([], "U200"))

    def nothing(url):
        raise OSError("down")
    failed = ec.fetch(tmp_path, get=nothing, sleep=lambda s: None, log=lambda *a, **k: None)
    assert len(failed) == 8 and len(ec.load(tmp_path).lines["RATE2"].t) == len(old["y2_t"]) and ec.state(tmp_path)[0] == failed
    keys = {w[0] for w in needs.of_economy(ec.state(tmp_path))}
    assert "economy:calendar" in keys and any(k.startswith("economy:y2,") for k in keys) and [w[0] for w in needs.of_economy(None)] == ["economy"]


def test_a_number_counts_from_its_publication_on():
    friday = np.array([ec.ms("2026-12-24"), ec.ms("2026-12-25")])
    at = {n: str(np.datetime64(int(ec.known_at(n, friday)[-1]), "ms"))[:16] for n in ec.RAW}
    assert at["y2"] == at["vix"] == "2026-12-26T00:00" and at["euro"] == "2026-12-25T16:00" and at["parked"] == "2026-12-25T19:00" and at["tga"] == "2026-12-28T22:00"
    assert ec.known_at("tga", friday)[0] == friday[1] + 22 * H and ec.known_at("held", friday[:1])[0] == friday[0] + 2 * DAY + 22 * H


def test_a_line_looks_back_only(eco):
    got = made()
    for name, line in eco.lines.items():
        cut = line.t[-40]
        less = {k: v[:np.searchsorted(ec.known_at(k[:-2], got[k[:-2] + "_t"]), cut, side="right")] if k[:-2] in ec.RAW else v for k, v in got.items()}
        other = ec.Economy(less).lines[name]
        n = np.searchsorted(line.t, cut)
        for what in ("shock", "week", "month", "above", "place"):
            np.testing.assert_allclose(getattr(other, what)[:n], getattr(line, what)[:n], err_msg=f"{name} {what}")
    line = eco.lines["RATE2"]
    assert line.last(np.array([line.t[5] - 1, line.t[5], line.t[-1] + 8 * DAY])).tolist() == [4, 5, -1]


@pytest.mark.parametrize("width", [60, 1440])
def test_no_method_sees_the_future(eco, width):
    """Signals up to a moment stay the same when everything after it is different."""
    m = {k: v.copy() for k, v in M.items()}
    cut = len(m["t"]) * 3 // 4 // 1440 * 1440
    for k in "ohlc":
        m[k][cut:] *= 1.5
    a, b = known.Frame(M, width), known.Frame(m, width)
    end = M["t"][cut]
    got = made()
    for n in ec.RAW:
        late = ec.known_at(n, got[f"{n}_t"]) > end
        got[f"{n}_v"][late] = got[f"{n}_v"][late] * 1.3 + .1
    other, said = ec.Economy(got), 0
    for name, f in em.METHODS.items():
        em.ECONOMY = eco
        x = f(a)
        em.ECONOMY = other
        y = f(b)
        keep = [z["i"][a.t[z["i"]] + width * MIN <= end] for z in (x, y)]
        assert np.array_equal(*keep) and np.array_equal(x["side"][:len(keep[0])], y["side"][:len(keep[1])]), name
        said += len(keep[0]) > 0
    em.ECONOMY = eco
    assert said > len(em.METHODS) * .7


def test_pairs_are_opposites_and_unknown_numbers_say_nothing(eco, monkeypatch):
    x = known.Frame(M, 240)
    for name in ("RATE2_SHOCK", "FEAR_BREAK", "FOMC_DRIFT", "MATH_NEXT", "MATH_SWITCH"):
        a, b = em.METHODS[name](x), em.METHODS[name + "FADE" if name[:4] != "MATH" else name + "_FADE"](x)
        assert np.array_equal(a["i"], b["i"]) and np.array_equal(a["side"], -b["side"]) and len(a["i"]), name
    assert all(re.fullmatch(r"[A-Z0-9_]+", k) for k in em.METHODS) and len(em.METHODS) == 122 and rk.SUITES[-2:] == (rk.ECONOMY, rk.CHAOS)
    monkeypatch.setattr(em, "ECONOMY", None)
    assert not any(len(f(x)["i"]) for f in em.METHODS.values())


def test_the_small_model_learns_what_is_there_and_nothing_from_noise():
    rng = np.random.default_rng(1)
    x = rng.normal(size=(900, 4))
    noise = rng.normal(size=900)
    f = em.taught(x, .5 * x[:, 0] + noise, 1)
    ok = np.isfinite(f)
    assert ok.sum() > 600 and np.corrcoef(f[ok], x[ok, 0])[0, 1] > .8
    y = noise.copy()
    y[500:] = 99
    assert np.array_equal(em.taught(x, noise, 1)[:501], em.taught(x, y, 1)[:501], equal_nan=True)


def test_words_of_the_economy_have_names(eco):
    got = ew.words(eco, M["t"][::30])
    assert len(got) == 9 * 3 * 3 and all(hl.words(w).startswith("[экономика: ") for w in got) and all(np.isfinite(v).mean() > .5 for v in got.values())


FEED = """<?xml version="1.0"?><rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns:rss="http://purl.org/rss/1.0/" xmlns:dc="http://purl.org/dc/elements/1.1/"><rss:channel rdf:about="x"/>%s</rdf:RDF>"""


def item(handle, title, words="", date="2026-12-01", key=""):
    return (f'<rss:item rdf:about="https://d.repec.org/n?u={handle}&amp;r=&amp;r=fmk"><rss:title>{title}</rss:title><rss:description>{words}</rss:description>'
            f'<dc:creator>A. Author</dc:creator><dc:subject>{key}</dc:subject><dc:date>{date}</dc:date></rss:item>')


def test_papers_of_repec_join_the_others(tmp_path):
    body = (FEED % "".join([item("RePEc:fip:fednsr:1", "Monetary policy and the limit order book", date="2026"), item("RePEc:arx:papers:2612.11507", "Hawkes processes", key="inflation"),
                            item("RePEc:fip:fednsr:1", "Monetary policy and the limit order book", date="2026"), item("javascript:1", "Bad"), item("RePEc:fip:fednsr:2", "No date", date="soon")])).encode()
    got = repec.parse(body)
    assert [(g[0], g[3]) for g in got] == [("RePEc:fip:fednsr:1", "2026-01-01"), ("2612.11507", "2026-12-01")] and got[0][4] == ["A. Author"]
    with pytest.raises(ValueError):
        repec.parse(b"<!DOCTYPE x>" + body)
    state = kn.load(tmp_path)
    state |= {"tried": 9e9, "zbmath": {"tried": 9e9, "updated": 0, "errors": [], "steps": {}, "with_markets": {}}}
    kn.add(state["papers"], *kn.read_paper("2612.11507", "Hawkes processes", "", "2026-12-15", ["math.PR"]))
    kn.store(tmp_path, state)
    asked = []
    state = kn.refresh(tmp_path, now=1.8e9, sleep=lambda s: None, log=lambda *a, **k: None, ask=lambda r: asked.append(r) or body)
    p = state["papers"]
    assert asked == list(repec.REPORTS) and len(p) == 2 and state["repec"]["new"] == 1
    assert p["RePEc:fip:fednsr:1"]["market"] and {"ECON", "MARKET"} <= set(p["RePEc:fip:fednsr:1"]["fields"]) and len(p["RePEc:fip:fednsr:1"]["categories"]) == len(repec.REPORTS)
    assert "src" not in p["2612.11507"] and {"HAWKES", "ECON"} <= set(p["2612.11507"]["fields"])
    assert ("ECON", "MARKET", 3) in kn.links(state) and "ECON" in hl.FIELD_WORDS


def test_a_silent_repec_is_told_to_the_board(tmp_path):
    def down(report):
        raise OSError("502")
    state = kn.load(tmp_path) | {"tried": 9e9, "zbmath": {"tried": 9e9, "updated": 9e9, "errors": [], "steps": {}, "with_markets": {}}}
    kn.store(tmp_path, state)
    state = kn.refresh(tmp_path, now=1.8e9, sleep=lambda s: None, log=lambda *a, **k: None, ask=down)
    assert len(state["repec"]["errors"]) == 3 and "repec" in {w[0] for w in needs.of_knowledge(state)}
