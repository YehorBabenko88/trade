"""Outside records: read whole, never from the future, and the measure of their worth finds a planted law and not luck."""
import hashlib
import io
import json
import zipfile

import numpy as np
import pytest

pytest.importorskip("numba")
from strategy_audit import hypothesis_language as hl, outside as ou, run_outside as ro  # noqa: E402

MIN = 60_000


def archive(text):
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("a.csv", text)
    return b.getvalue()


def test_files_are_checked_and_days_fill_a_month_that_is_not_over():
    row = lambda t: f"{t},1,1,1,2.5,10,{t},0,5,4,0,0\n"                                                      # noqa: E731
    pages = {}
    for d, scale in (("2026-12-01", 1), ("2026-12-02", 1000)):
        a = ou.ends(2026, 12)[0] + (d[-1] == "2") * ou.DAY
        body = archive("open_time,x\n" + row(a * scale))
        pages[f"BTCUSDT-1m-{d}.zip"] = body
        pages[f"BTCUSDT-1m-{d}.zip.CHECKSUM"] = hashlib.sha256(body).hexdigest().encode() + b"  x"
    got = ou.klines("spot")(2026, 12, ou.ends(2026, 12)[0] + 2 * ou.DAY + 5, lambda u: pages.get(u.split("/")[-1]))
    assert np.diff(got["t"]).tolist() == [ou.DAY] and got["buy"].tolist() == [4, 4] and got["c"].tolist() == [2.5, 2.5]
    pages["BTCUSDT-1m-2026-12-01.zip.CHECKSUM"] = b"0" * 64
    with pytest.raises(ValueError):
        ou.klines("spot")(2026, 12, ou.ends(2026, 12)[0] + ou.DAY, lambda u: pages.get(u.split("/")[-1]))


def test_liquidations_trickle_in_and_go_on_where_they_stopped(tmp_path, monkeypatch):
    a = ou.ends(*ou.FIRST)[0]
    r = lambda i, t, sym, amount, match: [["pos", i, a + t, None, sym, amount, 100.0, None, match, 1, None, None]]     # noqa: E731
    first = [r(1, 5, "tBTCUSD", 2.0, 0), r(1, 5, "tBTCUSD", 2.0, 1), r(2, 9, "tETHUSD", 5.0, 0)] + [r(9, 10 + k, "tXRPUSD", 1.0, 0) for k in range(496)] + [r(3, MIN, "tBTCF0:USTF0", -3.0, 0)]
    # the second page is short although years follow it: only an exchange with nothing left ends the reading
    every, sizes, asked, clock = first + [r(4, 2 * MIN, "tBTCUST", 1.0, 0), r(5, 3 * ou.DAY, "tBTCUSD", 4.0, 0)], [500, 2], [], [0.0]

    def get(url):
        asked.append(int(url.split("start=")[1].split("&")[0]))
        return json.dumps([x for x in every if x[0][2] >= asked[-1]][:sizes[len(asked) - 1] if len(asked) <= 2 else 500]).encode()
    go = lambda: ou.trickle(tmp_path, 30, now=(a + 5 * ou.DAY) / 1000, get=get, sleep=lambda s: clock.__setitem__(0, clock[0] + s), clock=lambda: clock[0])      # noqa: E731
    assert go()["at"] == a + MIN and clock[0] == 30 and len(asked) == 1                                      # one page in half a minute
    assert ou.forced(tmp_path, a + 9 * ou.DAY) is None
    assert go()["at"] == a + 2 * MIN and asked == [a, a + MIN] and ou.forced(tmp_path, a + 5 * ou.DAY) is None
    for _ in range(9):
        state = go()
    assert state["at"] == a + 5 * ou.DAY and asked[2:] == [a + 2 * MIN, a + 3 * ou.DAY, a + 3 * ou.DAY + 1, a + 4 * ou.DAY + 1]
    got = ou.forced(tmp_path, a + 5 * ou.DAY)
    assert got["t"].tolist() == [a, a + MIN, a + 2 * MIN, a + 3 * ou.DAY] and got["longs"].tolist() == [200, 0, 100, 400] and got["shorts"].tolist() == [0, 300, 0, 0]


def test_words_do_not_know_the_future_and_say_what_they_mean(monkeypatch):
    n, g = 8 * 1440, np.random.default_rng(1)
    t = 1_600_000_020_000 // MIN * MIN + np.arange(n) * MIN
    price = 100 * np.exp(np.cumsum(g.normal(size=n)) * 1e-4)
    base = {"spot": {"t": t, "c": price, "v": np.full(n, 10.), "buy": np.full(n, 7.)}, "futures": {"t": t, "c": price * 1.001, "v": np.full(n, 40.), "buy": np.full(n, 10.)},
            "coinbase": {"t": t, "c": price * 1.002, "v": np.full(n, 5.)}, "forced": {"t": t[::50], "longs": np.full(len(t[::50]), 1e6), "shorts": np.zeros(len(t[::50])), "until": np.array([t[-1] + MIN])},
            "large": {"t": t[::5], "oi": np.linspace(100, 200, len(t[::5])), "top": np.full(len(t[::5]), 2.), "all": np.full(len(t[::5]), 1.)}}
    monkeypatch.setattr(ou, "load", lambda d, k: base[k])
    monkeypatch.setattr(ou, "forced", lambda d, last: base["forced"])
    fill = np.array([3000, 9000])
    x = ou.words(None, {"t": t, "c": price}, fill)
    assert {hl.field(k) for k in x} == set(ou.FIELDS) and len({hl.words(k) for k in x}) == len(x) == 78
    y = {k: v[1] for k, v in x.items()}
    assert y["PLACES.american_late@5"] == pytest.approx(np.log(1.002)) and y["PLACES.spot_delta_late@5"] == pytest.approx(.4) and y["PLACES.futures_delta_whole@60"] == pytest.approx(-.5)
    assert y["FORCED.side_late@60"] < -.9 and y["CROWD.against_late@5"] == pytest.approx(np.log(2)) and y["CROWD.interest_late@60"] > 0
    later = {k: {a: (b.copy() if a in ("t", "until") else np.where(v["t"] >= t[9000], b * 3 + 1, b)) if a != "until" else b for a, b in v.items()} for k, v in base.items()}
    monkeypatch.setattr(ou, "load", lambda d, k: later[k])
    monkeypatch.setattr(ou, "forced", lambda d, last: later["forced"])
    for k, v in ou.words(None, {"t": t, "c": price}, fill).items():
        assert v == pytest.approx(x[k], nan_ok=True), k


def test_worth_tells_a_law_from_luck():
    n = 48 * 1400
    g = np.random.default_rng(2)
    t = ro.evaluate.ms("2020-03-01") + np.arange(n) * 30 * MIN
    x = np.tanh(g.normal(size=(n, 20)))
    week = np.arange(n) // 336
    for effect, found in ((.05, True), (0, False)):
        y = effect * x[:, 3] + g.normal(size=n)
        assert (ro.weekly(ro.forecasts(x, y, t) * y, week)[2] < .001) == found
