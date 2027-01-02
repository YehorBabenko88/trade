"""The news: what is read from a file of GDELT, when it is known, and rules that cannot see the future."""
import json
import sys
from datetime import date
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "math/scripts"), str(ROOT / "math/tests")]
pytest.importorskip("numba")
from strategy_audit import gdelt, known as kn, news_methods as nm, run_known as rk, run_news as rn  # noqa: E402
from strategy_audit.data import DAY, MIN  # noqa: E402
from test_audit_known import walk  # noqa: E402

M = walk(200_000)
N = len(gdelt.COLUMNS)


def made(days=170, seed=3, before=32):
    rng = np.random.default_rng(seed)
    t = M["t"][0] - before * DAY + np.arange(days * 96) * gdelt.QUARTER
    x = np.zeros((len(t), N))
    for k, topic in enumerate(gdelt.TOPICS):
        n = rng.poisson(700 if topic == "ALL" else 4, len(t)) + (0 if topic == "ALL" else rng.poisson(30, len(t)) * (rng.random(len(t)) < .01))
        tone = rng.normal(-1, .5, len(t))
        x[:, 4 * k:4 * k + 4] = np.column_stack([n, n * tone, n * (tone ** 2 + 4), n * .1])
    x[:, 4 * len(gdelt.TOPICS):] = rng.poisson(50, (len(t), len(gdelt.EVENTS)))
    x[500:503] = np.nan
    return t, x


T, X = made()


def mention(address, tone="-2.5", event="1", kind="1"):
    return "\t".join([event, "20240110210000", "20240110210000", kind, "site", address, "1", "-1", "0", "0", "1", "50", "3000", tone, "", ""])


def event(a, b, quad, scale="-5", root="1"):
    x = [""] * 61
    x[7], x[17], x[25], x[29], x[30] = a, b, root, str(quad), scale
    return "\t".join(x)


def test_a_quarter_of_an_hour_is_read():
    sec = "https://www.site.com/2024/01/10/sec-approves-spot-bitcoin-etfs-a1b2c3d4e5.html"
    texts = "\n".join([mention(sec), mention(sec, event="2"), mention("https://a.org/news/fed-raises-interest-rates-again", "-6"), mention("https://a.org/x/local-football-club-wins"),
                       mention("book", kind="2"), "broken line", ""])
    x, shown = gdelt.read(texts, "\n".join([event("USA", "CHN", 4), event("USA", "USA", 1, "3"), event("", "", 2, root="0")]), 7)
    x = dict(zip(gdelt.COLUMNS, x))
    assert x["ALL_n"] == 3 and x["CRYPTO_n"] == x["RULES_n"] == x["MONEY_n"] == 1 and x["CRIME_n"] == 0                     # an article counts once, however many events it tells of
    assert x["CRYPTO_tone"] == -2.5 and x["FED_n"] == 1 and x["FED_grim"] == 1 and x["ALL_tone2"] == 2 * 6.25 + 36
    assert x["deeds_bad"] == x["great_deeds_bad"] == 1 and x["words_good"] == 1 and x["great_good"] == 0 and x["goldstein"] == -2
    assert [q[4] for q in shown] == ["sec approves spot bitcoin etfs", "fed raises interest rates again"] and shown[0][0] == 7 and shown[0][6] == 2
    assert gdelt.topics_of(["garda", "accounts"], "x.ie") == [] and gdelt.headline("http://[broken")[0] == []


def test_a_day_keeps_what_is_missing_as_unknown(tmp_path, monkeypatch):
    asked = []

    def get(session, name, md5=None, tries=5):
        asked.append(name)
        if "1000" in name[8:12]:
            raise ValueError("damaged")
        return mention("https://a.org/bitcoin-falls-below-forty-thousand") if "mentions" in name else event("RUS", "UKR", 4)
    monkeypatch.setattr(gdelt, "get", get)
    day = date(2024, 1, 10)
    sums = {f"{at:%Y%m%d%H%M%S}.{k}.CSV.zip": "x" for at in gdelt.stamps(day)[8:] for k in ("mentions", "export")}
    assert gdelt.one_day(tmp_path, day, sums) == ("2024-01-10", 87, 1) and len(asked) < 2 * 89
    with np.load(tmp_path / "2024-01-10.npz") as z:
        assert np.isnan(z["x"][:8]).all() and np.isnan(z["x"][40]).all() and z["x"][9, gdelt.COLUMNS.index("FALL_n")] == 1
        assert len(z["t"]) == 96 and np.diff(z["t"]).tolist() == [gdelt.QUARTER] * 95 and len(json.loads(str(z["titles"]))) == 87


def test_numbers_of_a_line_follow_from_the_files_known_by_then():
    table = nm.Table(T, X, gdelt.COLUMNS)
    when = T[5000] + gdelt.LATE
    c = gdelt.COLUMNS.index
    now, old = X[4997:5001], X[4997 - 2880:4997]
    burst, tone, n = (v[0] for v in table.at("CRYPTO", np.array([when]), 4))
    assert n == now[:, c("CRYPTO_n")].sum()
    share = np.nansum(old[:, c("CRYPTO_n")]) / np.nansum(old[:, c("ALL_n")])
    assert burst == pytest.approx(2 * (np.sqrt(n + .375) - np.sqrt(share * now[:, c("ALL_n")].sum() + .375)))
    mean = np.nansum(old[:, c("CRYPTO_tone")]) / np.nansum(old[:, c("CRYPTO_n")])
    assert np.sign(tone) == np.sign(now[:, c("CRYPTO_tone")].sum() / n - mean)
    assert table.at("CRYPTO", np.array([when - 1]), 4)[2][0] == X[4996:5000, c("CRYPTO_n")].sum()                            # a moment earlier the last file is not there yet
    assert np.isnan(table.at("CRYPTO", np.array([T[502] + gdelt.LATE, T[-1] + DAY, T[0] + DAY]), 4)[0]).all()                 # a hole, the end of the news, no month before


@pytest.mark.parametrize("width", [15, 60, 240])
def test_no_rule_uses_the_future(width, monkeypatch):
    cut = 150_240
    whole, early = kn.Frame(M, width), kn.Frame({k: v[:cut] for k, v in M.items()}, width)
    monkeypatch.setattr(nm, "TABLE", nm.Table(T, X, gdelt.COLUMNS))
    a = {name: f(whole) for name, f in nm.METHODS.items()}
    keep = T + gdelt.LATE <= M["t"][cut - 1] + MIN
    monkeypatch.setattr(nm, "TABLE", nm.Table(T[keep], X[keep], gdelt.COLUMNS))
    fired = 0
    for name, f in nm.METHODS.items():
        b, k = f(early), a[name]["i"] < early.n
        assert np.array_equal(a[name]["i"][k], b["i"]) and np.array_equal(a[name]["side"][k], b["side"]), name
        np.testing.assert_allclose(a[name]["stop"][k], b["stop"], rtol=1e-7)
        fired += len(b["i"]) > 0
    assert fired > (100 if width < 240 else 60)
    for line in nm.LINES:
        for other, one in nm.OPPOSITE.items():
            p, q = a[f"{line}_{other}"], a[f"{line}_{one}"]
            assert np.array_equal(p["i"], q["i"]) and np.array_equal(p["side"], -q["side"])


def test_names_are_counted_and_silent_without_news(monkeypatch):
    assert len(nm.METHODS) == len(nm.LINES) * len(nm.RULES) + 2 and not set(nm.METHODS) & {*rk.KNOWN.methods, *rk.MORE.methods, *rk.PRICE.methods}
    assert all(len(f"{rk.title('15M', n, rk.NEWS)}_BASE") <= 40 for n in nm.METHODS) and rk.looks(rk.NEWS) == rk.looks(rk.PRICE) + len(nm.METHODS) * 120
    monkeypatch.setattr(nm, "TABLE", None)
    x = kn.Frame({k: v[:60_000] for k, v in M.items()}, 60)
    assert all(len(f(x)["i"]) == 0 for f in nm.METHODS.values())


def test_turning_points_are_extremes():
    h = np.array([100, 101, 104, 103, 100, 99, 97, 98, 101, 106, 105, 101.])
    at, way = rn._turns(h, h, .05)
    assert at.tolist() == [2, 6] and way.tolist() == [1, -1]


def test_news_put_at_the_turns_are_found(monkeypatch):
    monkeypatch.setattr(rn, "TURNS", (.05,))
    x = X.copy()
    rows, _ = rn._turns(M["h"], M["l"], .05)
    near = np.searchsorted(T, M["t"][rows])
    x[near, 4 * gdelt.TOPICS.index("WAR")] += 60
    out, _ = rn.turns(M, nm.Table(T, x, gdelt.COLUMNS))
    got = out["0.05"]["lines"]
    if got:
        assert got["WAR|hour_around"]["with_news"] > .9 > .5 > abs(got["FED|hour_around"]["more"])
