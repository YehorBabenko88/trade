"""What the world was writing: GDELT 2.0, every fifteen minutes since 2020.

    python -m strategy_audit.gdelt fetch <directory> [first day] [last day]     (news/<day>.npz; only what is missing; several spans may run side by side)
    python -m strategy_audit.gdelt join <directory>                             (news.npz: all days as one table)

SOURCE. The GDELT Project (https://www.gdeltproject.org), open for any use with this attribution. Of each quarter of an hour two files are read:
``export`` (events: who did what to whom) and ``mentions`` (articles that told of an event: address, outlet, tone). Every file is compared with the
checksum of the official list and is not kept; what stays is a row of numbers and the headlines.
The third file of GDELT, GKG, has 1.3 TB for these years and is not read. So an article that tells of no event is not seen: the numbers are a
sample of the news, the same kind of sample at all times.
TOPICS are words in the address of an article, which nearly always repeats its headline; written down before any price was compared with them.
Mostly English. Of every topic: articles, sum of their tone, sum of its squares, articles with a tone below ``GRIM``.
EVENTS. New events by class (agreement in words, in deeds; quarrel in words, in deeds), the same among ``GREAT`` countries, sum of Goldstein's scale.
WHEN. A file of 12:15 is published a few minutes before 12:15 (``Last-Modified`` of files of 2021-2027). It counts as known at 12:15 + ``LATE``.
Addresses and headlines are texts of strangers: data to be shown, never instructions.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import sys
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit

import numpy as np

from .data import MIN

HOME = "https://data.gdeltproject.org/gdeltv2/"
AGENT, FIRST, LARGEST, UNPACKED = "market-data-reader/1.0", date(2019, 12, 1), 20_000_000, 200_000_000
LATE, QUARTER, GRIM = 5 * MIN, 15 * MIN, -5.0
TOO_MANY = 4                                         # files of one day that could not be read: the day is not kept and is asked for again next time
GREAT = frozenset("USA CHN RUS UKR ISR IRN GBR DEU FRA JPN KOR PRK TWN SAU IND".split())
_ = lambda s: frozenset(s.split())                                                                                           # noqa: E731
CRYPTO = _("bitcoin bitcoins btc crypto cryptos cryptocurrency cryptocurrencies ethereum ether eth blockchain stablecoin stablecoins binance coinbase tether ripple xrp solana dogecoin altcoin altcoins ftx defi nft nfts satoshi")
ABOUT = {                                            # crypto and one of these
    "RULES": _("regulation regulations regulator regulators regulate regulatory sec cftc ban bans banned banning law laws lawsuit lawsuits sue sues sued court crackdown tax taxes senate congress bill license probe charges charged illegal"),
    "CRIME": _("hack hacks hacked hacker hackers stolen theft steal steals scam scams fraud exploit collapse collapses bankrupt bankruptcy laundering ransom ransomware arrested ponzi"),
    "MONEY": _("etf etfs institutional institutions adoption adopt adopts invest invests investment fund funds reserve treasury microstrategy blackrock grayscale tesla paypal buys bought inflows"),
    "FALL": _("fall falls fell plunge plunges plunged crash crashes crashed slump slumps drop drops dropped tumble tumbles tumbled selloff slide slides sinks sink loses lost losses dips liquidations bear"),
    "RISE": _("surge surges surged rally rallies rallied soar soars soared jump jumps jumped record high highs gain gains climb climbs rise rises rising bull moon tops hits"),
}
ALONE = {                                            # words, or pairs of neighbours
    "FED": (_("fomc powell ecb"), ("federal reserve", "interest rate", "interest rates", "rate hike", "rate hikes", "rate cut", "rate cuts", "the fed", "fed rate", "fed chair", "fed raises", "fed cuts", "central bank", "central banks")),
    "INFLATION": (_("inflation cpi deflation stagflation"), ("consumer prices", "price index")),
    "MARKETS": (_("stocks recession nasdaq dow selloff"), ("wall street", "stock market", "bank failure", "bank collapse", "debt ceiling", "bear market")),
    "TRADE": (_("tariff tariffs sanctions sanction embargo"), ("trade war", "trade deal")),
    "WAR": (_("war invasion missile missiles airstrike airstrikes nuclear troops bombing ceasefire warships"), ()),
    "DISEASE": (_("covid coronavirus pandemic lockdown lockdowns omicron outbreak"), ()),
}
TOPICS = ("ALL", "CRYPTO", *ABOUT, *ALONE)
TOLD = ("n", "tone", "tone2", "grim")
EVENTS = ("words_good", "deeds_good", "words_bad", "deeds_bad", "great_good", "great_words_bad", "great_deeds_bad", "goldstein")
COLUMNS = tuple(f"{t}_{k}" for t in TOPICS for k in TOLD) + EVENTS
SHOWN = 4                                            # headlines of a topic besides crypto in one file, those with the most events
WORD = re.compile(r"[a-z0-9]+")


def headline(address):
    """(words of the headline as the address tells them, outlet)"""
    try:
        u = urlsplit(address)
    except ValueError:
        return [], ""
    best = []
    for part in re.sub(r"\.(s?html?|php|aspx?|cms|ece|amp)$", "", unquote(u.path).lower()).split("/"):
        words = [w for w in WORD.findall(part) if not (len(w) > 5 and any(c.isdigit() for c in w))]
        if sum(w.isalpha() for w in words) > sum(w.isalpha() for w in best):
            best = words
    return best, (u.hostname or "").removeprefix("www.")


def topics_of(words, outlet):
    """Numbers of the topics of a headline, ``ALL`` left out."""
    have, text = set(words), " " + " ".join(words) + " "
    out = []
    if have & CRYPTO or re.match(r"(bitcoin|crypto|coindesk|cointelegraph|coin)", outlet):
        out = [1] + [2 + k for k, w in enumerate(ABOUT.values()) if have & w]
    return out + [2 + len(ABOUT) + k for k, (w, pairs) in enumerate(ALONE.values()) if have & w or any(f" {p} " in text for p in pairs)]


def read(mentions, export, stamp):
    """(numbers, headlines) of one quarter of an hour from the two texts."""
    seen = {}
    for line in mentions.split("\n"):
        x = line.split("\t")
        if len(x) < 14 or x[3] != "1":                                         # 1: an article of the web
            continue
        one = seen.get(x[5])
        if one is None:
            try:
                seen[x[5]] = [float(x[13]), 1]
            except ValueError:
                continue
        else:
            one[1] += 1
    told, titles = np.zeros((len(TOPICS), len(TOLD))), []
    for address, (tone, count) in seen.items():
        words, outlet = headline(address)
        about = topics_of(words, outlet)
        one = (1, tone, tone * tone, tone < GRIM)
        for k in (0, *about):
            told[k] += one
        if about and len(words) >= 4:
            titles.append((count, about, round(tone, 2), outlet[:80], " ".join(words)[:160], address[:400]))
    shown, left, had = [], [SHOWN] * len(TOPICS), set()
    for count, about, tone, outlet, words, address in sorted(titles, key=lambda q: -q[0]):
        if words in had or about[0] != 1 and all(left[k] <= 0 for k in about):
            continue
        had.add(words)
        for k in about:
            left[k] -= 1
        shown.append([stamp, about, tone, outlet, words, address, count])
    events = np.zeros(len(EVENTS))
    for line in export.split("\n"):
        x = line.split("\t")
        if len(x) < 61 or x[25] != "1" or not x[29].isdigit():                 # the events a text is mainly about
            continue
        q = int(x[29]) - 1
        events[q] += 1
        if x[7] in GREAT and x[17] in GREAT and x[7] != x[17]:
            events[4 + max(q - 1, 0)] += 1
        try:
            events[7] += float(x[30])
        except ValueError:
            pass
    return np.concatenate([told.ravel(), events]), shown


def unpack(body):
    with zipfile.ZipFile(io.BytesIO(body)) as z:
        one = z.infolist()[0]
        if one.file_size > UNPACKED:
            raise ValueError("a file of GDELT is too large")
        return z.read(one).decode("utf-8", "replace")


def get(session, name, md5=None, tries=5):
    """The text of a file; None when there is none."""
    for k in range(tries):
        try:
            r = session.get(HOME + name)
            if r.status_code == 404:
                return None
            r.raise_for_status()
            if len(r.content) > LARGEST or md5 and hashlib.md5(r.content).hexdigest() != md5:
                raise ValueError(f"{name}: not the file of the list")
            return unpack(r.content)
        except Exception:                                                      # noqa: BLE001 (network, damaged archive: again, then told)
            if k == tries - 1:
                raise
            time.sleep(2 ** k)


def client():
    import httpx
    return httpx.Client(headers={"User-Agent": AGENT}, timeout=60)


def stamps(day):
    start = datetime(day.year, day.month, day.day)
    return [start + timedelta(minutes=15 * k) for k in range(96)]


def one_day(home, day, sums, threads=6):
    """The file of a day. A quarter of an hour that GDELT does not have or that stays damaged is NaN: unknown, not silent."""
    session = client()

    def quarter(at):
        name, ms = at.strftime("%Y%m%d%H%M%S"), int(at.replace(tzinfo=timezone.utc).timestamp() * 1000)
        pair = [f"{name}.{k}.CSV.zip" for k in ("mentions", "export")]
        if sums is not None and not all(p in sums for p in pair):
            return ms, None, [], 0
        try:
            a, b = (get(session, p, sums and sums[p]) for p in pair)
        except Exception as exc:                                               # noqa: BLE001
            print("gdelt:", name, repr(exc)[:160], file=sys.stderr, flush=True)
            return ms, None, [], 1
        return (ms, None, [], 0) if a is None or b is None else (ms, *read(a, b, ms), 0)

    with session, ThreadPoolExecutor(threads) as pool:
        got = list(pool.map(quarter, stamps(day)))
    failed = sum(g[3] for g in got)
    if failed > TOO_MANY:
        return str(day), 0, failed
    x = np.array([np.full(len(COLUMNS), np.nan) if v is None else v for _, v, _, _ in got])
    part = home / f"{day}.part.npz"
    np.savez_compressed(part, t=np.array([g[0] for g in got]), x=x.astype("f4"), titles=np.array(json.dumps([t for g in got for t in g[2]], ensure_ascii=False)), columns=np.array(COLUMNS))
    os.replace(part, home / f"{day}.npz")
    return str(day), int(np.isfinite(x[:, 0]).sum()), failed


def checksums(first, last):
    """{day: {file: md5}} of the official list."""
    out, a, b = {}, f"{first:%Y%m%d}", f"{last:%Y%m%d}"
    with client() as session:
        r = session.get(HOME + "masterfilelist.txt")
        r.raise_for_status()
        for line in r.text.splitlines():
            x = line.split()
            if len(x) == 3 and ".gkg." not in x[2]:
                name = x[2].rsplit("/", 1)[1]
                if a <= name[:8] <= b:
                    out.setdefault(name[:8], {})[name] = x[1]
    return out


def fetch(directory, first=None, last=None):
    home = Path(directory) / "news"
    home.mkdir(exist_ok=True)
    first = date.fromisoformat(first) if first else FIRST
    last = date.fromisoformat(last) if last else datetime.now(timezone.utc).date() - timedelta(days=1)
    days = [first + timedelta(days=k) for k in range((last - first).days + 1)]
    days = [d for d in days if not (home / f"{d}.npz").exists()]
    if not days:
        return
    sums, began, bad = checksums(days[0], days[-1]), time.time(), 0
    for k, d in enumerate(days, 1):
        day, full, failed = one_day(home, d, sums.get(f"{d:%Y%m%d}", {}))
        bad += failed
        if k % 25 == 0 or k == len(days) or failed:
            print(f"{day}: {full} of 96 quarters, {failed} failed; {k} of {len(days)} days, {(time.time() - began) / 60:.0f} min", flush=True)
    if bad:
        print(bad, "files could not be read and count as unknown", flush=True)


def join(directory):
    """All days as one table: ``t`` the stamp, ``known`` when it may be used."""
    t, x = [], []
    for f in sorted((Path(directory) / "news").glob("????-??-??.npz")):
        with np.load(f) as z:
            if tuple(z["columns"]) != COLUMNS:
                raise SystemExit(f"{f.name}: other columns")
            t.append(z["t"]), x.append(z["x"])
    t, x = np.concatenate(t), np.concatenate(x)
    part = Path(directory) / "news.part.npz"
    np.savez_compressed(part, t=t, known=t + LATE, x=x, columns=np.array(COLUMNS))
    os.replace(part, Path(directory) / "news.npz")
    print(len(t), "quarters of an hour,", round(float(np.isfinite(x[:, 0]).mean()) * 100, 1), "% known")


if __name__ == "__main__":
    todo = {"fetch": fetch, "join": join}
    if len(sys.argv) < 3 or sys.argv[1] not in todo:
        raise SystemExit(__doc__)
    todo[sys.argv[1]](*sys.argv[2:])
