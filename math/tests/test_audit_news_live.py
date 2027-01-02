"""The news for the chart: where a surge begins and ends, what it is told with, and that a day is read once."""
import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "math/scripts")]
pytest.importorskip("numba")
from strategy_audit import gdelt, news_live as nl, news_methods as nm  # noqa: E402
from strategy_audit.data import DAY, MIN  # noqa: E402

NOW = int(datetime(2026, 12, 20, 12, 7, tzinfo=timezone.utc).timestamp() * 1000)
C = gdelt.COLUMNS.index


def quarter(ms, crypto=2, **more):
    x = np.zeros(len(gdelt.COLUMNS))
    x[[C("ALL_n"), C("CRYPTO_n")]] = 500, crypto
    x[[C("ALL_tone"), C("ALL_tone2"), C("CRYPTO_tone"), C("CRYPTO_tone2")]] = -500, 2500, -crypto, 5 * crypto
    x[C("words_good"):] = 50
    for k, v in more.items():
        x[C(k)] = v
    return x


def test_a_surge_begins_high_and_ends_low():
    n = np.nan
    assert nl.surges(np.array([0, 3, 2, 1.6, 1.4, 2.9, 3.1, n, 2, 4.])) == [(1, 3), (6, 6), (9, 9)]
    assert nl.surges(np.array([n, 2.9])) == []


def test_a_surge_is_told_with_its_own_headlines():
    t = np.arange(NOW // DAY * DAY - 40 * DAY, NOW, gdelt.QUARTER)
    t = t[t + gdelt.LATE <= NOW]
    k = len(t) - 20
    x = np.array([quarter(s, 60 if k <= i < k + 3 else 2) for i, s in enumerate(t)])
    head = lambda s, topics, text, count: [int(s), topics, -1.0, "a.com", text, "https://a.com/" + text, count]                 # noqa: E731
    told = [head(t[k], [1], "sec sues binance", 9), head(t[k + 1], [1], "sec sues binance", 30), head(t[k + 1], [1, 2], "bitcoin falls", 12), head(t[k], [11], "missiles", 99), head(t[k - 40], [1], "old", 99)]
    titles = lambda d: [q for q in told if datetime.fromtimestamp(q[0] / 1000, timezone.utc).date() == d]                        # noqa: E731
    found = [r for r in nl.rows(nm.Table(t, x, gdelt.COLUMNS), titles) if r[2] == "CRYPTO"]
    assert len(found) == 1
    assert "WORLD" not in {r[2] for r in nl.rows(nm.Table(t, x, gdelt.COLUMNS), titles)}
    known, until, _, burst, _, articles, shown = found[0]
    assert known == t[k] + gdelt.LATE and until == t[k + 5] + gdelt.LATE and burst > 10 and articles == 182             # the window of an hour ends three quarters later
    assert [h["text"] for h in shown] == ["sec sues binance", "bitcoin falls"] and "url" not in shown[0]
    assert nl.rows(nm.Table(t, x, gdelt.COLUMNS), titles, since=int(known) + 1) == []


def test_days_come_from_files_and_today_quarter_by_quarter(tmp_path, monkeypatch):
    asked, whole = [], []

    def one_day(home, day, sums):
        whole.append(day)
        t = np.array([int(a.replace(tzinfo=timezone.utc).timestamp() * 1000) for a in gdelt.stamps(day)])
        np.savez(home / f"{day}.npz", t=t, x=np.array([quarter(s) for s in t]).astype("f4"), titles=np.array("[]"), columns=np.array(gdelt.COLUMNS))
        return str(day), 96, 0

    def one_quarter(session, at, stamp):
        asked.append(at)
        return None if at.hour == 12 and not late else (quarter(stamp), [[stamp, [1], 0.0, "a.com", "bitcoin", "", 1]])
    clock, late = [NOW / 1000], False
    monkeypatch.setattr(gdelt, "one_day", one_day)
    reader = nl.Reader(tmp_path, now=lambda: clock[0])
    reader.quarter = one_quarter
    assert reader.look() and len(whole) == nl.BACK and max(whole) == date(2026, 12, 19) and len(asked) == 49                  # 00:00 ... 12:00, the last is not there yet
    assert not reader.look() and len(asked) == 50                                                                               # asked again, and only it
    late = True
    assert reader.look() and len(asked) == 51 and len(reader.titles(date(2026, 12, 20))) == 49 and len(reader.table().t) == nl.BACK * 96 + 49
    clock[0] += 86400
    assert reader.look() and whole[-1] == date(2026, 12, 20) and all(abs(k) >= NOW // DAY * DAY + DAY for k in reader.quarters)


def test_a_day_that_was_not_read_is_not_kept(tmp_path, monkeypatch):
    def get(*a, **k):
        raise OSError("no network")
    monkeypatch.setattr(gdelt, "get", get)
    assert gdelt.one_day(tmp_path, date(2024, 1, 10), None) == ("2024-01-10", 0, 96) and not list(tmp_path.iterdir())
    reader = nl.Reader(tmp_path, now=lambda: NOW / 1000)
    with pytest.raises(OSError):
        reader.look()
    n = []
    monkeypatch.setattr(gdelt, "one_day", lambda *a: n.append(a) or ("", 0, 96))
    with pytest.raises(OSError):
        reader.look()
    assert not n                                                                                                                # the failed days wait an hour


def test_the_table_is_written_as_told():
    import os
    dsn = os.environ.get("POSTGRES_DSN", "")
    if "55991" not in dsn:
        pytest.skip("a disposable database is required")
    import psycopg
    sys.path.insert(0, str(ROOT / "grid"))
    from grid.migrations import MIGRATIONS
    with psycopg.connect(dsn, autocommit=True) as con:
        con.execute("DROP TABLE IF EXISTS news_events,news_reading")
        for sql in next(s for v, _, s in MIGRATIONS if v == 89):
            con.execute(sql)
        row = (NOW, NOW + 5 * MIN, "WAR", 4.5, None, 7, [{"t": NOW, "tone": 1.0, "outlet": "a", "text": "«war»"}])
        nl.store(con, [row], 0, NOW)
        nl.store(con, [row], NOW - DAY, NOW - DAY)
        assert con.execute("SELECT count(*),max(headlines->0->>'text') FROM news_events").fetchone() == (1, "«war»")
        assert con.execute("SELECT until_ts FROM news_reading").fetchone()[0].timestamp() * 1000 == NOW                        # never goes back
        con.execute("DROP TABLE news_events,news_reading")


def test_the_words_of_the_news_do_not_know_the_future(tmp_path, monkeypatch):
    from strategy_audit import hypothesis_language as hl, news_words as nw
    rng = np.random.default_rng(4)
    t = NOW // DAY * DAY - 90 * DAY + np.arange(90 * 96) * gdelt.QUARTER
    x = np.array([quarter(s, 4) for s in t])
    for k in range(len(gdelt.TOPICS)):
        n = rng.poisson(600 if k == 0 else 5, len(t))
        x[:, 4 * k:4 * k + 4] = np.column_stack([n, -n, 5 * n, n * 0])
    when = t[[60 * 96, 70 * 96]] + 7 * MIN
    a = nw.words(nm.Table(t, x, gdelt.COLUMNS), when)
    assert {hl.field(w) for w in a} == {"NEWS"} and len(a) == 42 == len({hl.words(w) for w in a}) and not any(w.partition("@")[0] in hl.words(w) for w in a)
    assert np.isfinite(np.array(list(a.values()))).mean() > .9
    later = x.copy()
    later[t + gdelt.LATE > when[0]] *= 9
    b = nw.words(nm.Table(t, later, gdelt.COLUMNS), when)
    assert all(np.array_equal(a[w][0], b[w][0], equal_nan=True) for w in a) and any(a[w][1] != b[w][1] for w in a)
    assert nw.atoms(tmp_path, {}, None) == {}
