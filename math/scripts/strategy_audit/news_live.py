"""The news for the chart: when the world suddenly wrote more than usual about something, and what. Kept fresh by the service ``news``.

    python -m strategy_audit.news_live live <directory>        (POSTGRES_DSN; every ``PAUSE`` seconds: missing days, quarters of today, table ``news_events``)
    python -m strategy_audit.news_live rebuild <directory>     (POSTGRES_DSN; the whole table from ``news.npz`` and the files of the days)

A row is one surge of one line (``news_methods.LINES``), measured over the last hour as the strategies measure it: it begins when the burst reaches
``BURST`` and lasts until it falls below ``LEAVE``. ``ts`` is the moment its first quarter was known. ``burst`` is the strongest value of the whole surge and
the headlines are those of its first hours: right for looking back at a chart, not known at ``ts``. Strategies never read this table.
Headlines are texts of strangers: shown as text, never followed.
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path

import numpy as np

from . import gdelt
from .data import DAY, MIN
from .news_methods import BURST, LINES, Table

PAUSE, LEAVE, BACK, AGAIN = 300, 1.5, 46, 2                     # seconds; end of a surge; days read; days written again every time
HOUR, TOLD, SHOWN, HURRY = 4, 6 * 60 * MIN, 5, 6 * 60 * MIN     # quarters of the window; headlines of the first six hours; how long a missing file is asked for
EPOCH = date(1970, 1, 1)
TELLS = {"CONFLICT": ("WAR", "TRADE")}                          # whose headlines this line shows
DRAWN = tuple(k for k in LINES if k != "WORLD")                 # the number of all articles follows the hour of the day, so its surges tell nothing


def surges(burst):
    """(first, last) of every surge."""
    out, start = [], None
    for i, v in enumerate(burst.tolist()):
        if start is None:
            start = i if v >= BURST else None
        elif not v >= LEAVE:                                    # also where nothing is known
            out.append((start, i - 1))
            start = None
    return out + ([(start, len(burst) - 1)] if start is not None else [])


def rows(table, titles, since=0):
    """[(known, last quarter known, line, burst, tone, articles, headlines)] of the surges that began at ``since`` or later; ``titles``: day -> headlines of it."""
    found = []
    for line in DRAWN:
        burst, tone, n = table.at(line, table.t + gdelt.LATE, HOUR)
        for a, b in surges(burst):
            if table.t[a] + gdelt.LATE >= since:
                top = a + int(np.argmax(burst[a:b + 1]))
                found.append((int(table.t[a]), int(table.t[b]), line, float(burst[top]), float(tone[top]) if np.isfinite(tone[top]) else None, int(n[top])))
    out = []
    for a, b, line, *numbers in sorted(found):
        about = {gdelt.TOPICS.index(k) for k in TELLS.get(line, (line,))}
        first, last = a - (HOUR - 1) * gdelt.QUARTER, min(b, a + TOLD)
        told, had = [], set()
        for day in range(first // DAY, last // DAY + 1):
            told += [q for q in titles(EPOCH + timedelta(days=day)) if first <= q[0] <= last and about & set(q[1])]
        shown = []
        for stamp, _, mood, outlet, words, _, count in sorted(told, key=lambda q: -q[6]):
            if words not in had and len(shown) < SHOWN:
                had.add(words)
                shown.append({"t": stamp, "tone": mood, "outlet": outlet, "text": words})
        out.append((a + gdelt.LATE, b + gdelt.LATE, line, *numbers, shown))
    return out


def day_file(home, day):
    with np.load(home / f"{day}.npz") as z:
        return z["t"], z["x"], json.loads(str(z["titles"]))


def store(con, found, since, until):
    """Replaces the rows from ``since`` on; ``until`` is the last quarter that was read."""
    at = lambda ms: datetime.fromtimestamp(ms / 1000, timezone.utc)                                # noqa: E731
    with con.transaction(), con.cursor() as cur:
        cur.execute("DELETE FROM news_events WHERE ts>=%s", (at(since),))
        cur.executemany("""INSERT INTO news_events(ts,until_ts,line,burst,tone,articles,headlines) VALUES(%s,%s,%s,%s,%s,%s,%s)""",
                        [(at(a), at(b), line, burst, tone, n, json.dumps(shown, ensure_ascii=False)) for a, b, line, burst, tone, n, shown in found])
        cur.execute("""INSERT INTO news_reading(id,until_ts,read_at) VALUES(1,%s,now())
          ON CONFLICT(id) DO UPDATE SET until_ts=greatest(news_reading.until_ts,excluded.until_ts),read_at=now()""", (at(until),))


def connect():
    import psycopg
    return psycopg.connect(os.environ["POSTGRES_DSN"], autocommit=True)


class Reader:
    """Days that are over come from their files, the others quarter by quarter."""

    def __init__(self, directory, now=time.time):
        self.home, self.now = Path(directory) / "news", now
        self.home.mkdir(exist_ok=True)
        self.days, self.quarters, self.tried = {}, {}, {}

    def look(self):
        """Reads what is new; True when there was something."""
        ms, new = int(self.now() * 1000), False
        today = datetime.fromtimestamp(ms / 1000, timezone.utc).date()
        span = [today - timedelta(days=k) for k in range(BACK, -1, -1)]
        self.days = {d: v for d, v in self.days.items() if d >= span[0]}
        for d in span:
            over = ms > (datetime(d.year, d.month, d.day, tzinfo=timezone.utc) + timedelta(days=1, minutes=30)).timestamp() * 1000
            if d in self.days or not over:
                continue
            if not (self.home / f"{d}.npz").exists() and ms - self.tried.get(d, 0) > 60 * MIN:          # a day that failed: once an hour
                self.tried[d] = ms
                print("news:", *gdelt.one_day(self.home, d, None), flush=True)
            if (self.home / f"{d}.npz").exists():
                self.days[d], new = day_file(self.home, d), True
        with gdelt.client() as session:
            for d in span:
                for at in [] if d in self.days else gdelt.stamps(d):
                    stamp = int(at.replace(tzinfo=timezone.utc).timestamp() * 1000)
                    if stamp > ms or stamp in self.quarters or ms - stamp > HURRY and self.quarters.get(-stamp):
                        continue
                    got = self.quarter(session, at, stamp)
                    self.quarters[stamp if got else -stamp] = got or True        # a minus: asked, not there yet
                    new |= got is not None
        whole = {int(t) for v in self.days.values() for t in v[0]}
        self.quarters = {k: v for k, v in self.quarters.items() if abs(k) not in whole and abs(k) > ms - 3 * DAY}
        return new

    @staticmethod
    def quarter(session, at, stamp):
        pair = [gdelt.get(session, f"{at:%Y%m%d%H%M%S}.{k}.CSV.zip", tries=2) for k in ("mentions", "export")]
        return None if None in pair else gdelt.read(*pair, stamp)

    def table(self):
        t, x = [v[0] for v in self.days.values()], [v[1] for v in self.days.values()]
        live = sorted(k for k in self.quarters if k > 0)
        if live:
            t.append(np.array(live)), x.append(np.array([self.quarters[k][0] for k in live]))
        t, x = np.concatenate(t), np.concatenate(x).astype("f8")
        o = np.argsort(t)
        return Table(t[o], x[o], gdelt.COLUMNS)

    def titles(self, day):
        if day in self.days:
            return self.days[day][2]
        return [q for k, v in self.quarters.items() if k > 0 and k // DAY == (day - EPOCH).days for q in v[1]]


def turn(reader, connect=connect):
    """One look at GDELT and, when there is something new, the last days of the table."""
    if not reader.look():
        return None
    table = reader.table()
    since = int(reader.now() * 1000) - AGAIN * DAY
    found = rows(table, reader.titles, since)
    with connect() as con:
        store(con, found, since, int(table.t[-1]))
    return len(found)


def live(directory):
    from . import needs
    reader, told = Reader(directory), None
    while True:
        try:
            n = turn(reader)
            if told is None or told != "ok":
                print("news: reading,", n, "surges in the last days", flush=True)
            told = "ok"
        except Exception as exc:                                               # noqa: BLE001 (network or database away: the next turn tries again)
            text = f"{type(exc).__name__}"
            if told != text:
                print("news:", repr(exc)[:300], file=sys.stderr, flush=True)
                needs.fail(directory, "новости GDELT", RuntimeError(text))
            told = text
        time.sleep(PAUSE)


def rebuild(directory):
    with np.load(Path(directory) / "news.npz") as z:
        table = Table(z["t"], z["x"].astype("f8"), z["columns"].tolist())
    home = Path(directory) / "news"

    @lru_cache(maxsize=4)
    def titles(day):
        return day_file(home, day)[2] if (home / f"{day}.npz").exists() else []
    found = rows(table, titles)
    with connect() as con:
        store(con, found, 0, int(table.t[-1]))
    print(len(found), "surges of", len(DRAWN), "lines stored")


if __name__ == "__main__":
    todo = {"live": live, "rebuild": rebuild}
    if len(sys.argv) != 3 or sys.argv[1] not in todo:
        raise SystemExit(__doc__)
    todo[sys.argv[1]](sys.argv[2])
