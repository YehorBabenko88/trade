"""Numbers of the economy, each with the moment from which anyone could know it.

    python -m strategy_audit.economy fetch <directory>      (economy.npz; the service does it once a day)

SOURCES, official, free, without a key, read whole each time (a few small files):
    US Treasury           par yields of 2 and 10 years, real yield of 10 years; the Treasury's account at the central bank (Daily Treasury Statement)
    New York Fed          money parked overnight (reverse repo), securities the central bank holds (SOMA)
    European Central Bank euro reference rate in dollars
    Cboe                  VIX, the expected restlessness of American shares
    Federal Reserve       days of the SCHEDULED decisions on the rate (known months before); the statement comes at 14:00 in New York
Nothing about this computer is sent. Release days of inflation and jobs are missing: their publisher (bls.gov) refuses programs, and it is not
gone round. They are seen only through the yields and the news.

WHEN A VALUE COUNTS AS KNOWN (``KNOWN``), on the late side: yields and VIX at midnight UTC after their day; the euro at 16:00 UTC; reverse repo at 19:00 UTC; the
Treasury's account at 22:00 UTC of the next day that has a statement; the central bank's holdings of a Wednesday on Friday 22:00 UTC. These series
are hardly ever revised, but what is read is today's version of them.

LINES, and the side on which each is usually said to help risky things (``GOOD``, a convention and not a finding):
    RATE2 RATE10 REAL    yields: lower            CURVE   ten years less two: higher       HOPE  expected inflation (nominal less real): higher
    FEAR                 VIX: lower               EURO    a weaker dollar: higher
    LIQUID               holdings less the Treasury's account less reverse repo: higher (loans of the central bank to banks are not in it)
    MACRO                mean of the eight shocks, each with its side
"""
from __future__ import annotations

import csv
import io
import json
import re
import sys
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np

from .data import DAY
from .outside import get

FIRST, HOUR, GAP = 2019, 3_600_000, 1.0
TREASURY = "https://home.treasury.gov/resource-center/data-chart-center/interest-rates/daily-treasury-rates.csv/{0}/all?type={1}&field_tdr_date_value={0}&page&_format=csv"
STATEMENT = "https://api.fiscaldata.treasury.gov/services/api/fiscal_service/v1/accounting/dts/operating_cash_balance"
NEWYORK, ECB = "https://markets.newyorkfed.org/api/", "https://data-api.ecb.europa.eu/service/data/EXR/D.USD.EUR.SP00.A?format=csvdata&startPeriod="
CBOE, FED = "https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv", "https://www.federalreserve.gov/monetarypolicy/"
ACCOUNTS = ("Federal Reserve Account", "Treasury General Account (TGA)", "Treasury General Account (TGA) Closing Balance")      # the statement changed twice
RAW = ("y2", "y10", "r10", "vix", "euro", "tga", "parked", "held")
GOOD = {"RATE2": -1, "RATE10": -1, "REAL": -1, "CURVE": 1, "HOPE": 1, "FEAR": -1, "EURO": 1, "LIQUID": 1}
LINES = (*GOOD, "MACRO")
STALE = 7 * DAY                                                # older than this a value tells nothing of today
USUAL, MONTH, YEAR = 60, 20, 250                              # values


def ms(text, form="%Y-%m-%d"):
    return int(datetime.strptime(text, form).replace(tzinfo=timezone.utc).timestamp() * 1000)


def number(text):
    try:
        return float(text)
    except (TypeError, ValueError):
        return np.nan


def series(rows):
    """Sorted (day, value) without holes and doubles."""
    rows = {int(t): float(v) for t, v in rows if np.isfinite(v)}
    t = np.array(sorted(rows), "i8")
    return t, np.array([rows[k] for k in t.tolist()], "f8")


# ------------------------------------------------------------------ sources

def treasury(kind, columns, years, get=get, sleep=time.sleep):
    out = {c: [] for c in columns}
    for y in years:
        for row in csv.DictReader(io.StringIO((get(TREASURY.format(y, kind)) or b"").decode("utf-8-sig"))):
            for c in columns:
                out[c].append((ms(row["Date"], "%m/%d/%Y"), number({k.upper(): v for k, v in row.items() if k}.get(c.upper()))))
        sleep(GAP)
    return [series(out[c]) for c in columns]


def statement(since, get=get):
    """Closing balance of the Treasury's account, billions."""
    rows, page = {}, 1
    while True:
        q = urllib.parse.urlencode({"filter": f"record_date:gte:{since}", "fields": "record_date,account_type,close_today_bal,open_today_bal", "page[size]": 10000, "page[number]": page})
        got = json.loads(get(f"{STATEMENT}?{q}"))
        for r in got["data"]:
            if r["account_type"] in ACCOUNTS:
                v = number(r["close_today_bal"])
                if not np.isfinite(v) and r["account_type"] == ACCOUNTS[2]:
                    v = number(r["open_today_bal"])              # so the newer files name the column
                if np.isfinite(v):
                    rows[ms(r["record_date"])] = v / 1e3
        if page >= got["meta"]["total-pages"]:
            return series(rows.items())
        page += 1


def parked(since, until, get=get):
    got = json.loads(get(f"{NEWYORK}rp/reverserepo/propositions/search.json?startDate={since}&endDate={until}"))
    day = {}
    for r in got["repo"]["operations"]:
        if r["operationType"] == "Reverse Repo":
            t = ms(r["operationDate"])
            day[t] = day.get(t, 0) + number(r["totalAmtAccepted"]) / 1e9
    return series(day.items())


def held(get=get):
    return series((ms(r["asOfDate"]), number(r["total"]) / 1e9) for r in json.loads(get(f"{NEWYORK}soma/summary.json"))["soma"]["summary"] if int(r["asOfDate"][:4]) >= FIRST)


def euro(since, get=get):
    return series((ms(r["TIME_PERIOD"]), number(r["OBS_VALUE"])) for r in csv.DictReader(io.StringIO(get(ECB + since).decode("utf-8-sig"))))


def vix(get=get):
    return series((ms(r["DATE"], "%m/%d/%Y"), number(r["CLOSE"])) for r in csv.DictReader(io.StringIO(get(CBOE).decode("utf-8-sig"))) if int(r["DATE"][-4:]) >= FIRST)


def decisions(pages, upcoming=""):
    """Moments of the scheduled statements. A meeting without a second paper (the note on carrying it out) was called at short notice; in 2020, when
    the pages are older, those are named here."""
    days = set()
    for text in pages:
        found = set(re.findall(r"monetary(20\d{6})a\.htm", text))
        notes = set(re.findall(r"monetary(20\d{6})a1\.htm", text))
        days |= {d for d in found if d in notes or d[:4] in ("2019", "2020")}
    days -= {"20191011", "20200303", "20200315", "20200323", "20200331", "20200827"}
    out = [datetime.strptime(d, "%Y%m%d").replace(hour=14, tzinfo=ZoneInfo("America/New_York")) for d in days]
    return np.array(sorted(int(d.timestamp() * 1000) for d in out), "i8")


def fetch(directory, now=None, get=get, sleep=time.sleep, log=print):
    """All sources again. One that fails keeps what it gave before; its name goes into ``failed``."""
    now = datetime.fromtimestamp(now or time.time(), timezone.utc)
    years, since, today = range(FIRST, now.year + 1), f"{FIRST}-01-01", now.strftime("%Y-%m-%d")
    file = Path(directory) / "economy.npz"
    kept, failed = {}, []
    if file.exists():
        with np.load(file) as z:
            kept = {k: z[k] for k in z.files}

    def meetings():
        pages = [get(f"{FED}fomccalendars.htm"), *(get(f"{FED}fomchistorical{y}.htm") or b"" for y in (2019, 2020))]
        t = decisions([p.decode("utf-8", "replace") for p in pages])
        if len(t) < 40:
            raise ValueError("the calendar of the central bank reads differently")
        return [(t, np.ones(len(t)))]
    for names, read in ((("y2", "y10"), lambda: treasury("daily_treasury_yield_curve", ("2 Yr", "10 Yr"), years, get, sleep)), (("r10",), lambda: treasury("daily_treasury_real_yield_curve", ("10 Yr",), years, get, sleep)),
                        (("tga",), lambda: [statement(since, get)]), (("parked",), lambda: [parked(since, today, get)]), (("held",), lambda: [held(get)]), (("euro",), lambda: [euro(since, get)]),
                        (("vix",), lambda: [vix(get)]), (("meetings",), meetings)):
        try:
            for name, (t, v) in zip(names, read()):
                if len(t) < .9 * len(kept.get(f"{name}_t", ())) or not len(t):
                    raise ValueError("fewer values than before")
                kept[f"{name}_t"], kept[f"{name}_v"] = t, v
        except Exception as exc:                                    # one office that does not answer must not silence the others
            failed.append(f"{names[0]}: {repr(exc)[:120]}")
        sleep(GAP)
    if kept:
        kept["failed"] = np.array(failed, "U200")
        part = file.with_suffix(".part.npz")
        np.savez_compressed(part, **kept)
        part.replace(file)
    log("economy:", {n: (len(kept.get(f"{n}_t", ())), str(np.datetime64(int(kept[f"{n}_t"][-1]), "ms"))[:10] if f"{n}_t" in kept else None) for n in (*RAW, "meetings")}, "failed:", failed or "none", flush=True)
    return failed


# ------------------------------------------------------------------ lines

def known_at(name, day):
    """The moment from which the value of each day counts as known."""
    if name in ("y2", "y10", "r10", "vix"):
        return day + DAY
    if name == "euro":
        return day + 16 * HOUR
    if name == "parked":
        return day + 19 * HOUR
    if name == "held":
        return day + 2 * DAY + 22 * HOUR
    last = datetime.fromtimestamp(int(day[-1]) / 1000, timezone.utc) + timedelta(days=1)               # tga: the next day that has a statement
    while last.weekday() > 4:
        last += timedelta(days=1)
    return np.r_[day[1:], int(last.timestamp() * 1000)] + 22 * HOUR


def joined(parts, f):
    """A line made of several series: at every moment one of them changed, ``f`` of the last known of each."""
    t = np.unique(np.concatenate([k for k, _ in parts]))
    at = [np.searchsorted(k, t, side="right") - 1 for k, _ in parts]
    ok = np.all([a >= 0 for a in at], axis=0) & np.all([t - k[np.maximum(a, 0)] <= 2 * STALE for a, (k, _) in zip(at, parts)], axis=0)
    return t[ok], f(*(v[a[ok]] for a, (_, v) in zip(at, parts)))


def rolling(v, n):
    """Mean and spread of the ``n`` values BEFORE each."""
    mean, spread = np.full(len(v), np.nan), np.full(len(v), np.nan)
    if len(v) > n:
        w = np.lib.stride_tricks.sliding_window_view(v[:-1], n)
        mean[n:], spread[n:] = w.mean(1), w.std(1)
    return mean, spread


class Line:
    """One number through time. Everything about a value uses the values before it only.

    shock   the last change in units of the usual change (``USUAL`` values)         week, month   the change over 5 and 20 values in the same units
    above   whether it stands above the mean of the 20 values before                place         its distance from the mean of the year before, in spreads
    """

    def __init__(self, t, v):
        self.t, self.v = t, v
        step = np.diff(v, prepend=np.nan)
        usual = np.full(len(v), np.nan)
        usual[1:] = rolling(step[1:], USUAL)[1] if len(v) > 1 else np.nan
        usual = np.where(usual > 0, usual, np.nan)
        back = lambda n: np.r_[np.full(min(n, len(v)), np.nan), v[:-n]] if n < len(v) else np.full(len(v), np.nan)          # noqa: E731
        mean, _ = rolling(v, MONTH)
        level, spread = rolling(v, YEAR)
        with np.errstate(invalid="ignore", divide="ignore"):
            self.shock, self.week, self.month = step / usual, (v - back(5)) / (usual * 5 ** .5), (v - back(MONTH)) / (usual * MONTH ** .5)
            self.above, self.place = np.where(np.isfinite(mean), np.sign(v - mean), np.nan), (v - level) / np.where(spread > 0, spread, np.nan)

    def last(self, when):
        """Number of the value known at each moment; -1 where there is none or it is too old."""
        k = np.searchsorted(self.t, when, side="right") - 1
        return np.where((k >= 0) & (when - self.t[np.maximum(k, 0)] <= STALE), k, -1)

    def at(self, what, when):
        k = self.last(when)
        return np.where(k >= 0, getattr(self, what)[np.maximum(k, 0)], np.nan)


class Economy:
    def __init__(self, got):
        raw = {n: (known_at(n, got[f"{n}_t"]), got[f"{n}_v"]) for n in RAW}
        less = lambda a, b: joined([raw[a], raw[b]], np.subtract)                                       # noqa: E731
        lines = {"RATE2": raw["y2"], "RATE10": raw["y10"], "REAL": raw["r10"], "CURVE": less("y10", "y2"), "HOPE": less("y10", "r10"), "FEAR": (raw["vix"][0], np.log(raw["vix"][1])),
                 "EURO": (raw["euro"][0], np.log(raw["euro"][1])), "LIQUID": joined([raw["held"], raw["tga"], raw["parked"]], lambda a, b, c: a - b - c)}
        self.lines = {k: Line(*v) for k, v in lines.items()}
        days = np.unique(np.concatenate([v.t // DAY * DAY for v in self.lines.values()])) + DAY         # once a day at midnight
        days = days[days <= max(v.t[-1] for v in self.lines.values()) + DAY]
        # every shock counts on the day it came and not again on the days after it
        x = np.array([np.where(days - v.t[np.maximum(v.last(days), 0)] < DAY, v.at("shock", days), np.nan) * GOOD[k] for k, v in self.lines.items()])
        many = np.isfinite(x).sum(0)
        ok = many >= 5
        self.lines["MACRO"] = Line(days[ok], np.cumsum(np.nansum(np.clip(x[:, ok], -4, 4), 0) / many[ok]))
        self.meetings = got["meetings_t"]


def load(directory):
    file = Path(directory) / "economy.npz"
    if not file.exists():
        return None
    with np.load(file) as z:
        got = {k: z[k] for k in z.files}
    return Economy(got) if all(f"{n}_t" in got for n in (*RAW, "meetings")) else None


def state(directory):
    """(failures of the last reading, age of the oldest daily series in days) or None."""
    file = Path(directory) / "economy.npz"
    if not file.exists():
        return None
    with np.load(file) as z:
        last = [int(z[f"{n}_t"][-1]) for n in RAW if f"{n}_t" in z.files]
        return [str(x) for x in z["failed"]], (time.time() * 1000 - min(last)) / DAY


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "fetch":
        raise SystemExit(__doc__)
    sys.stdout.reconfigure(encoding="utf-8")
    if len(fetch(sys.argv[2])) > 3:
        raise SystemExit("most sources did not answer")
