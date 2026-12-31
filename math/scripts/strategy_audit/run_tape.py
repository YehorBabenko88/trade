"""Strategies that look at nothing but the tape: its acceleration, and patterns of its prints. Every second of the archive.

    python -m strategy_audit.run_tape shapes <directory>              (tape-shapes.npz: typical two minutes of the tape, first half of 2023, no returns)
    python -m strategy_audit.run_tape trades <directory> [processes]  (seconds/, minutes.npz -> tape-patterns/<day>.npz)
    python -m strategy_audit.run_tape assess <directory> [processes]  (audit-tape.json, tape-pattern-trades.npz)
    python -m strategy_audit.run_tape publish <directory>             (POSTGRES_DSN; ``tape_patterns 1.0``)

A second is known at its end; the order meets the best price ``seconds.LATENCY_MS`` later. Long and short are mirror images, the long one is
described. SPEED is trades per second, USUAL the mean speed of the last hour, SHARE the part of the volume that takers bought, RANGE the mean height
of a minute of the last day.

ACCELERATION: the price is not looked at, only that the tape becomes faster and faster.
``ACC3 ACC6 ACC12``  the speed of the last 5 s is 3, 6 or 12 times the usual, 1.5 times that of the 5 s before, which was 1.5 times that of the 5 s before
                     them; SHARE of the last 5 s at least 65 %.
``ACCV``             the same with volume instead of trades, 6 times the usual.
``ACCMIN``           the same with whole minutes: 3 times the usual, each minute 1.5 times the one before; SHARE at least 60 %.
``WAKE``             five minutes at no more than 35 % of the usual speed, then 5 s at three times the usual, SHARE at least 65 %.
``BRAKE``            the end of an acceleration: within the last minute 5 s were ten times the usual, the price fell by three RANGES in two minutes, now
                     the speed is a quarter of that peak and there was no new low for ten seconds.
PATTERNS of the prints.
``PRINT``    the largest single trade of the last hour, at least 50 times the mean trade, is a purchase.
``PRINTS``   four seconds of the last minute with a purchase of at least 20 mean trades, none with such a sale.
``HIDDEN``   hidden buyer: in a minute takers sold at three times the usual volume and 70 % of it, the price did not fall by a quarter of a RANGE.
``DIVERGE``  a new low of 15 minutes in the last 5 s while SHARE of the last minute is at least 60 %.
``FLIP``     30 s with SHARE at most 30 %, then 10 s with at least 70 % at twice the usual speed.
``STAIR``    three stretches of 20 s, each with SHARE at least 60 %, more trades and a last price half a RANGE higher than the one before.
``SWEEP``    one second that runs through a whole RANGE with ten times the usual volume, SHARE at least 80 %.
``SIZE``     the mean trade of 30 s is four times that of the hour, SHARE at least 70 %.
``ROBOT``    in at least 27 of the last 30 seconds more was bought than sold.
``SHAPE01..12``  not invented by anyone: k-means of the two minutes before (12 stretches of 10 s: speed, SHARE, move of the price), learned on the first
             half of 2023 without looking at what came next, on minutes with 1.5 times the usual speed. Nearer to its shape than the median.

Each is traded ``WITH`` the tape and ``AGAINST`` it. ORDERS (``CFG``): stop 3, 8 or 20 RANGES away (0.08 % to 2 %) for at most 15, 60 or 115
minutes; target one, two or four stops; ``hold``, ``trail`` (the stop follows one distance behind), ``even`` (stop to the entry plus costs after one
distance), ``calm`` (out when in 7 of the last 10 s the tape is slower than 1.5 times the usual: the trade lives only while the tape runs),
``half`` (half at one distance, the rest protected and trailed); ``limit``: a resting bid at the best price instead of a market order, filled only when
a trade goes through it within a minute, so the entry pays the maker's fee.
FILTER ``ALL``; ``HOT``: the last hour moved more than usual for the week; ``BOOK``: the book within 3 bp leans to the trade; ``TREND``: the day before
went the way of the trade. A set-up gives one signal in half an hour (shapes: four hours); one position at a time.

Costs: taker 5.5 bp, maker 2 bp, 0.5 bp on market orders; funding. Controls: the same trade at five random seconds of the same day; what the price
did after the signal without any order. (The first run missed a stop when the price stopped at it exactly and the stop was a rounding error away, found by the
second reading in 1 of 86,460 trades; all days were run again.) Choice half year by half year on the past only, 2026 sealed. Written before any return was looked at.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from . import data, evaluate, run_flow as F, run_scalper as R, seconds, stats
from .engine import njit

STRATEGY = ("tape_patterns", "1.0")
SHAPES, LEARN = 12, ("2023-01-20", "2023-07-01")
SETUPS = ("ACC3", "ACC6", "ACC12", "ACCV", "ACCMIN", "WAKE", "BRAKE", "PRINT", "PRINTS", "HIDDEN", "DIVERGE", "FLIP", "STAIR", "SWEEP", "SIZE", "ROBOT",
          *(f"SHAPE{k:02d}" for k in range(1, SHAPES + 1)))
WAYS, FILTERS = ("WITH", "AGAINST"), ("ALL", "HOT", "BOOK", "TREND")
STOPS, HOLDS, TARGETS, MANAGE = (3, 8, 20), (900, 3600, 6900), (1, 2, 4), ("hold", "trail", "even", "calm", "half", "limit")
CFG = [(s, t, w) for s in range(3) for w in MANAGE for t in TARGETS if w != "half" or t == 1]
DEFAULT = CFG.index((1, 2, "hold"))
LEAST, MOST, COOLDOWN, SHAPE_COOLDOWN, REST, RANDOM = .0008, .02, 1800, 4 * 3600, 60, 5
AHEAD = (10, 30, 60, 300, 900, 3600)
PAD, DAY_S, T = R.PAD, R.DAY_S, F.T
EVENT = ("second", "setup", "side", "speed", "volume", "share", "size", "hot", "book", "trend", "range_bp", *(f"after_{a}" for a in AHEAD))
E = {n: i for i, n in enumerate(EVENT)}
CHECKS, SAMPLE = F.CHECKS, 60
ENGINE = {"hold": 0, "even": 1, "trail": 2, "half": 3, "calm": 4, "limit": 0}   # numbers of ``run_flow._ride``


# ------------------------------------------------------------------ what the tape says

def ago(x, k):
    """The value ``k`` seconds earlier."""
    return np.r_[np.full(k, np.nan), x[:-k]]


class Tape:
    """Sums of the last ``k`` seconds at the end of every second; ``x`` is a face of the day (``run_scalper.mirrored``)."""

    def __init__(self, x, spread):
        self.x, self.range = x, spread
        self.total = {n: np.cumsum(np.r_[0.0, v]) for n, v in (("b", x["buy"]), ("s", x["sell"]), ("n", x["n_buy"] + x["n_sell"]), ("v", x["buy"] + x["sell"]))}
        self.ok = self.sum_of(np.cumsum(np.r_[0, x["ok"]]), 3600) > 3500                       # the hour before is known
        with np.errstate(invalid="ignore", divide="ignore"):
            self.speed, self.volume = self("n", 3600) / 3600, self("v", 3600) / 3600
            self.size = np.where(self.speed > 0, self.volume / self.speed, np.nan)
        self.last = held(x["last"], x["hi"] > -np.inf)

    @staticmethod
    def sum_of(c, k):
        return np.r_[np.full(k - 1, np.nan), c[k:] - c[:-k]]

    def __call__(self, name, k):
        return self.sum_of(self.total[name], k)

    def share(self, k):
        with np.errstate(invalid="ignore", divide="ignore"):
            return self("b", k) / self("v", k)


def held(v, there):
    at = np.maximum.accumulate(np.where(there, np.arange(len(v)), 0))
    return v[at]


def rolling(v, k, how):
    """Extreme of the last ``k`` values at every place."""
    from scipy.ndimage import maximum_filter1d, minimum_filter1d
    f = maximum_filter1d if how == "max" else minimum_filter1d
    fill = -np.inf if how == "max" else np.inf
    return f(v, k, mode="constant", cval=fill, origin=(k - 1) // 2 if k % 2 else k // 2 - 1)


def signals(t):
    """{set-up: at the end of which seconds it is there} for the long side."""
    x, usual, usual_v, w = t.x, t.speed, t.volume, t.range
    out = {}
    with np.errstate(invalid="ignore", divide="ignore"):
        n5, v5, s5 = t("n", 5), t("v", 5), t.share(5)
        for k in (3, 6, 12):
            out[f"ACC{k}"] = (n5 / 5 >= k * usual) & (n5 >= 1.5 * ago(n5, 5)) & (ago(n5, 5) >= 1.5 * ago(n5, 10)) & (s5 >= .65)
        out["ACCV"] = (v5 / 5 >= 6 * usual_v) & (v5 >= 1.5 * ago(v5, 5)) & (ago(v5, 5) >= 1.5 * ago(v5, 10)) & (s5 >= .65)
        n60, s60 = t("n", 60), t.share(60)
        out["ACCMIN"] = (n60 / 60 >= 3 * usual) & (n60 >= 1.5 * ago(n60, 60)) & (ago(n60, 60) >= 1.5 * ago(n60, 120)) & (s60 >= .6)
        out["WAKE"] = (ago(t("n", 300), 5) / 300 <= .35 * usual) & (n5 / 5 >= 3 * usual) & (s5 >= .65)
        peak, low10, low120, high120 = rolling(n5, 60, "max"), rolling(x["lo"], 10, "min"), rolling(x["lo"], 120, "min"), rolling(x["hi"], 120, "max")
        out["BRAKE"] = (peak / 5 >= 10 * usual) & (high120 - low120 >= 3 * w) & (n5 <= .25 * peak) & (low10 > low120) & (t.last <= (high120 + low120) / 2)
        big = x["big"]
        out["PRINT"] = (big > 0) & (big >= rolling(np.abs(big), 3600, "max")) & (big >= 50 * t.size)
        many, sold = (Tape.sum_of(np.cumsum(np.r_[0, np.nan_to_num(q) >= 20 * t.size]), 60) for q in (big, -big))
        out["PRINTS"] = (many >= 4) & (sold == 0) & (big >= 20 * t.size)
        out["HIDDEN"] = (t("v", 60) / 60 >= 3 * usual_v) & (s60 <= .3) & (t.last >= ago(t.last, 60) - .25 * w)
        out["DIVERGE"] = (rolling(x["lo"], 5, "min") < ago(rolling(x["lo"], 895, "min"), 5)) & (s60 >= .6)
        s10, n10 = t.share(10), t("n", 10)
        out["FLIP"] = (ago(t.share(30), 10) <= .3) & (s10 >= .7) & (n10 / 10 >= 2 * usual)
        n20, s20 = t("n", 20), t.share(20)
        step = (s20 >= .6) & (n20 > ago(n20, 20)) & (t.last >= ago(t.last, 20) + .5 * w)
        out["STAIR"] = step & (ago(step.astype("f8"), 20) == 1) & (ago(s20, 40) >= .6)
        out["SWEEP"] = (x["hi"] - x["lo"] >= w) & (x["hi"] > -np.inf) & (t("v", 1) >= 10 * usual_v) & (t.share(1) >= .8)
        n30, v30 = t("n", 30), t("v", 30)
        out["SIZE"] = (v30 / n30 >= 4 * t.size) & (n30 >= 10) & (t.share(30) >= .7)
        out["ROBOT"] = Tape.sum_of(np.cumsum(np.r_[0, x["buy"] > x["sell"]]), 30) >= 27
    good = t.ok & x["ok"] & (usual > 0)
    return {k: np.nan_to_num(v).astype("?") & good for k, v in out.items()}


def windows(t, at):
    """The two minutes that end with second ``at`` as 36 numbers, and which of them have a lively tape."""
    rows = []
    with np.errstate(invalid="ignore", divide="ignore"):
        n10, share, move = t("n", 10), 2 * t.share(10) - 1, (t.last - ago(t.last, 10)) / t.range
        for back in range(110, -1, -10):
            k = at - back
            rows += [np.clip(np.log(np.maximum(n10[k] / 10 / t.speed[at], .05)), -3, 3) / 1.5, np.nan_to_num(share[k]), np.clip(np.nan_to_num(move[k]), -3, 3) / 1.5]
        lively = t.ok[at] & t.x["ok"][at] & (t("n", 120)[at] / 120 >= 1.5 * t.speed[at])
    return np.stack(rows, 1), lively


def nearest(z, centres):
    d = ((z[:, None, :] - centres[None]) ** 2).sum(2)
    k = d.argmin(1)
    return k, d[np.arange(len(z)), k]


def thinned(at, wait):
    keep, free = [], -1
    for s in at.tolist():
        if s >= free:
            keep.append(s)
            free = s + wait
    return keep


# ------------------------------------------------------------------ one day

def faces_of(directory, day, m):
    """The day from both sides with the tape read; None when the minutes around it are missing."""
    raw = R.window(directory, day, ("n_buy", "n_sell"))
    ms = int(dt.datetime.fromisoformat(day).replace(tzinfo=dt.timezone.utc).timestamp() * 1000)
    first = int(np.searchsorted(m["t"], ms))
    if first < 10_200 or first + 1440 > len(m["t"]) or m["t"][first] != ms:
        return None
    faces = {1: R.upright(raw), -1: R.mirrored(raw)}
    faces[-1].update(n_buy=raw["n_sell"], n_sell=raw["n_buy"])
    height = np.cumsum(np.r_[0.0, m["h"][first - 1560:first + 1440] - m["l"][first - 1560:first + 1440]])
    rows = np.arange(-120, 1440) + 1560                                          # known at the minute's open: the day before it
    spread = np.repeat((height[rows] - height[rows - 1440]) / 1440, 60)
    spread = np.r_[spread, np.full(PAD, spread[-1])]
    return raw, ms, first, {s: Tape(x, spread) for s, x in faces.items()}


@njit(cache=True)
def _rest(ok, bid, bid_lo, bid_in, ask_in, hi, lo, cb, cs, s, risk, goal, hold, out):
    """A bid at the best price after row ``s``; when a trade goes through it, the position lives from that second on."""
    px = bid_in[s + 1]
    for j in range(s + 1, min(s + 1 + REST, len(ok) - 2)):
        if not ok[j]:
            return False
        if lo[j] < px:
            before = ask_in[j]
            ask_in[j] = px
            done = F._ride(ok, bid, bid_lo, bid_in, ask_in, hi, cb, cs, j - 1, risk, goal, 0, hold, 0.0, out)
            ask_in[j] = before
            if done:
                out[4] -= 1
                out[5] += 1
            return done
    return False


def day_events(directory, day, m, centres):
    got = faces_of(directory, day, m)
    if got is None:
        return None
    raw, ms, first, tapes = got
    rng = np.random.default_rng(ms // 86_400_000 + 7)
    logs = np.diff(np.log(m["c"][first - 10_141:first + 1440]))
    square = np.cumsum(np.r_[0.0, logs ** 2])
    rows = np.arange(1440) + 10_140
    hot = np.sqrt((square[rows] - square[rows - 60]) / 60) / np.sqrt((square[rows] - square[rows - 10_080]) / 10_080)
    trend = np.log(m["c"][first - 1:first + 1439] / m["c"][first - 1441:first - 1])
    for t in tapes.values():
        t.x["cb"], t.x["cs"] = t.total["b"], t.total["s"]
        with np.errstate(invalid="ignore"):
            t.calm = (t("n", 5) / 5 < 1.5 * t.speed).astype("f8")
        t.stay, t.leave = np.cumsum(np.r_[0.0, 1 - t.calm]), np.cumsum(np.r_[0.0, t.calm])
    zero, events, trades, row = ms // 1000 - PAD, [], [], np.zeros(13)

    def ride(x, t, s, risk, goal, way, hold):
        if way == "limit":
            return _rest(x["ok"], x["bid"], x["bid_lo"], x["bid_in"], x["ask_in"], x["hi"], x["lo"], x["cb"], x["cs"], s, risk, goal, hold, row)
        a, b = (t.stay, t.leave) if way == "calm" else (x["cb"], x["cs"])
        return F._ride(x["ok"], x["bid"], x["bid_lo"], x["bid_in"], x["ask_in"], x["hi"], a, b, s, risk, goal, ENGINE[way], hold, F.COST, row)

    def keep(one, c, side, control):
        r = row
        trades.append((one, c, zero + r[0], zero + r[1], side, abs(r[2]), *r[3:9], abs(r[9]), abs(r[10]), control, abs(r[11]), abs(r[12])))

    for side, t in tapes.items():
        found = [(s, k) for k, v in enumerate(signals(t).values()) for s in thinned(np.flatnonzero(v[PAD:PAD + DAY_S]) + PAD, COOLDOWN)]
        at = np.arange(PAD, PAD + DAY_S, 10)
        z, lively = windows(t, at)
        shape, far = nearest(z, centres["centres"])
        fits = lively & (far <= centres["median"][shape])
        found += [(s, len(SETUPS) - SHAPES + k) for k in range(SHAPES) for s in thinned(at[fits & (shape == k)], SHAPE_COOLDOWN)]
        for s, setup in found:
            s, minute = int(s), (int(s) - PAD) // 60
            if not t.x["ok"][s + 1]:
                continue
            x, w = t.x, abs(t.x["bid"][s])
            mid = (x["bid_in"][s + 1] + x["ask_in"][s + 1]) / 2
            after = [((x["bid"][s + a] + x["ask"][s + a]) / 2 - mid) / w if x["ok"][s + a] else np.nan for a in AHEAD]
            one = len(events)
            with np.errstate(invalid="ignore", divide="ignore"):
                n5, v5 = t.total["n"][s + 1] - t.total["n"][s - 4], t.total["v"][s + 1] - t.total["v"][s - 4]
                events.append((ms // 1000 + s - PAD + 1, setup, side, n5 / 5 / t.speed[s], v5 / 5 / t.volume[s], (t.total["b"][s + 1] - t.total["b"][s - 4]) / v5 if v5 else .5,
                               v5 / n5 / t.size[s] if n5 else 0, hot[minute], R._flow(x, s, side, 1.0)["book_3bp"], side * trend[minute], t.range[s] / w * 1e4, *after))
            for turn, way_ in ((1, 0), (-1, 1)):
                u = tapes[side * turn]
                for c, (k, target, way) in enumerate(CFG):
                    risk = max(STOPS[k] * t.range[s], LEAST * w)
                    if risk > MOST * w:
                        continue
                    code = c + way_ * len(CFG)
                    if ride(u.x, u, s, risk, target * risk, way, HOLDS[k]):
                        keep(one, code, side * turn, 0)
                    if c == DEFAULT:
                        for r in rng.integers(PAD, PAD + DAY_S, RANDOM):
                            if ride(u.x, u, int(r), risk, target * risk, "hold", HOLDS[k]):
                                keep(one, code, side * turn, 2)
    t = np.array(trades, "f8").reshape(-1, len(F.TRADE))
    pick = rng.permutation(len(t))[:SAMPLE]
    bad = [reread(raw, tapes[1].calm, t[k], zero, events[int(t[k, 0])][0]) for k in pick]
    return {"events": np.array(events, "f8").reshape(-1, len(EVENT)), "trades": t, "checked": np.array([len(pick), *np.sum(np.array(bad, "i8").reshape(-1, len(CHECKS)), 0)])}


def reread(raw, calm, q, zero, known):
    """The second reading of ``run_flow`` (other code, untouched seconds), with the limit entry and the calm exit of this module."""
    k, _, way = CFG[int(q[1]) % len(CFG)]
    way = "hold" if q[T["control"]] else way
    if way == "limit":
        side, a, s = q[T["side"]], int(q[T["entry_s"]] - zero), int(known - zero) - 1
        inside, far = ("bid_in", "lo") if side > 0 else ("ask_in", "hi")
        px, seen = raw[inside][s + 1], raw[far][s + 1:a + 1]
        through = (seen > 0) & ((seen < px) if side > 0 else (seen > px))
        late = not s < a <= s + REST
        wrong = abs(px - q[T["px"]]) > 1e-6 or not through[-1] or through[:-1].any()
        x, q = dict(raw), q.copy()
        entry = "ask_in" if side > 0 else "bid_in"
        x[entry] = x[entry].copy()
        x[entry][a] = q[T["px"]]
        q[T["taker"]] += 1
        q[T["maker"]] -= 1
        rest = F.reread(x, q, zero, zero + a, "hold", HOLDS[k])
        return [int(late or rest[0]), int(wrong), *rest[2:]]
    flows = None
    if way == "calm":
        flows = (calm, 1 - calm) if q[T["side"]] > 0 else (1 - calm, calm)
    return F.reread(raw, q, zero, known, "flow" if way == "calm" else way, HOLDS[k], flows)


_M = {}


def _ready(directory):
    if not _M:
        m = data.load(directory)
        keep = m["t"] >= evaluate.ms("2022-12-01")
        _M.update({k: v[keep] for k, v in m.items()})
        file = Path(directory) / "tape-shapes.npz"
        if file.exists():
            with np.load(file) as z:
                _M["shapes"] = {k: z[k] for k in z.files}
    return _M


def _day(directory, day):
    m = _ready(directory)
    seconds.pace()
    x = day_events(directory, day, m, m["shapes"])
    if x is not None:
        part = Path(directory) / "tape-patterns" / f"{day}.{os.getpid()}.npz"
        np.savez(part, events=x["events"].astype("f8"), checked=x["checked"], when=x["trades"][:, :6], rest=x["trades"][:, 6:].astype("f4"))
        os.replace(part, part.with_name(f"{day}.npz"))
    return day, 0 if x is None else len(x["events"]), 0 if x is None else len(x["trades"]), [] if x is None else x["checked"].tolist()


def _windows(directory, day):
    seconds.pace()
    got = faces_of(directory, day, _ready(directory))
    if got is None:
        return np.zeros((0, 36))
    out = []
    for t in got[3].values():                                                    # both sides: a shape and its mirror image are learned alike
        z, lively = windows(t, np.arange(PAD, PAD + DAY_S, 60))
        out.append(z[lively])
    return np.concatenate(out)


def shapes(directory, processes=3):
    """k-means (Lloyd, twenty starts) of lively two-minute windows; nothing after a window is looked at."""
    from sklearn.cluster import KMeans
    from .books import low_priority
    low_priority()
    days = [f.stem for f in sorted((Path(directory) / "seconds").glob("????-??-??.npz")) if LEARN[0] <= f.stem < LEARN[1]][::3]
    with ProcessPoolExecutor(int(processes), initializer=low_priority) as pool:
        z = np.concatenate(list(pool.map(_windows, [str(directory)] * len(days), days)))
    z = z[np.random.default_rng(0).permutation(len(z))[:60_000]]
    model = KMeans(SHAPES, n_init=20, random_state=0).fit(z)
    k, d = nearest(z, model.cluster_centers_)
    order = np.argsort(-np.bincount(k, minlength=SHAPES))
    np.savez(Path(directory) / "tape-shapes.npz", centres=model.cluster_centers_[order], median=np.array([np.median(d[k == i]) for i in order]), share=np.bincount(k)[order] / len(z), windows=len(z))
    print(len(days), "days,", len(z), "windows, shares", np.round(np.bincount(k)[order] / len(z), 3).tolist())


def run_days(directory, processes=4):
    from .books import low_priority
    home = Path(directory) / "tape-patterns"
    home.mkdir(exist_ok=True)
    todo = [f.stem for f in sorted((Path(directory) / "seconds").glob("????-??-??.npz")) if not (home / f.name).exists()]
    todo.sort(key=lambda d: (dt.date.fromisoformat(d).toordinal() * 5 % 16, d))
    low_priority()
    with ProcessPoolExecutor(int(processes), initializer=low_priority) as pool:
        jobs = {pool.submit(_day, str(directory), d): d for d in todo}
        for f in as_completed(jobs):
            try:
                print(*f.result(), flush=True)
            except Exception as exc:
                print("FAILED", jobs[f], repr(exc)[:300], flush=True)


# ------------------------------------------------------------------ choice, controls, verdicts

def name_of(c):
    s, t, w = CFG[c % len(CFG)]
    return f"s{STOPS[s]}/{t}r/{w}"


def merge(directory):
    """One file of trades (float64 rows of ``F.TRADE``) per set-up; the event number counts over all days."""
    home = Path(directory) / "tape-patterns"
    files, n, checked = sorted(home.glob("????-??-??.npz")), 0, 0
    parts = {k: open(home / f"setup-{k}.bin", "wb") for k in range(len(SETUPS))}
    ev = []
    for f in files:
        with np.load(f) as z:
            e, w, r = z["events"], z["when"], z["rest"]
            checked = checked + z["checked"]
        of = e[w[:, 0].astype(int), E["setup"]].astype(int) if len(w) else np.zeros(0, int)
        w[:, 0] += n
        n += len(e)
        ev.append(e)
        for k in np.unique(of):
            parts[k].write(np.column_stack([w[of == k], r[of == k]]).astype("f8").tobytes())
    for f in parts.values():
        f.close()
    np.save(home / "events.npy", np.concatenate(ev))
    return checked, len(files)


def filtered(ev, t, rows, tag, against):
    from . import scalper_report as P
    of, sign = t[rows, 0].astype(int), -1 if against else 1
    if tag == "HOT":
        rows = rows[ev[of, E["hot"]] > 1]
    elif tag == "BOOK":
        rows = rows[sign * ev[of, E["book"]] > .2]
    elif tag == "TREND":
        rows = rows[sign * ev[of, E["trend"]] > 0]
    return P.alone(rows, t) if len(rows) else rows


def _setup(directory, k, trials):
    from . import scalper_report as P
    home, m = Path(directory) / "tape-patterns", _ready(directory)
    ev, t = np.load(home / "events.npy", mmap_mode="r"), np.fromfile(home / f"setup-{k}.bin").reshape(-1, len(F.TRADE))
    seconds.pace()
    funding = P.funding_of(t, m)
    net = P.net_of(t, funding)
    lo_ms, sealed = evaluate.ms(P.FIRST), evaluate.ms(evaluate.HOLDOUT)
    real, mine = t[:, T["control"]] == 0, np.asarray(ev[:, E["setup"]]) == k

    def told(rows):
        d = P.describe(rows, t, net, funding)
        if len(rows):
            d["exits"] = {n: round(float((t[rows, T["reason"]] == i).mean()), 3) for i, n in enumerate(F.REASONS) if (t[rows, T["reason"]] == i).any()}
            if "FLOW" in d["exits"]:
                d["exits"]["CALM"] = d["exits"].pop("FLOW")
        return d
    records, configs, save = [], {}, {}
    after, side_day = np.asarray(ev[mine][:, E["after_10"]:]), np.asarray(ev[mine][:, 0]) // DAY_S
    old = np.asarray(ev[mine][:, 0]) * 1000 < sealed
    move = {}
    for i, a in enumerate(AHEAD):
        ok = old & np.isfinite(after[:, i])
        if ok.sum() >= 50:
            move[str(a)] = [P.bp(after[ok, i].mean()), *map(P.bp, stats.ratio_interval(side_day[ok], after[ok, i], runs=500)), P.bp(after[np.isfinite(after[:, i]) & ~old, i].mean())]
    by_code = {c: np.flatnonzero(real & (t[:, 1] == c)) for c in range(2 * len(CFG))}
    for way_, way in enumerate(WAYS):
        for tag in FILTERS:
            seconds.pace()
            name = f"TP_{SETUPS[k]}_{way}_{tag}"
            variants = {name_of(c): filtered(ev, t, by_code[c + way_ * len(CFG)], tag, way_) for c in range(len(CFG))}
            variants = {c: r for c, r in variants.items() if len(r)}
            base = variants.get(name_of(DEFAULT), np.empty(0, int))
            if len(base) < 30:
                records.append({"strategy": name, "signals": int(mine.sum()), "verdict": None})
                continue
            rec = {"strategy": name, "default": name_of(DEFAULT), "variants": len(variants), "signals": int(mine.sum()), "whole_history": told(base), "controls": P.controls(base, t, net), "after_signal": move}
            oos, folds, chosen, new = P.walk(variants, t, net)
            if oos is not None and len(oos):
                d = stats.daily((t[oos, T["exit_s"]] * 1000).astype("i8"), net[oos], evaluate.ms(P.TESTS[0]), sealed)
                rec["walk_forward"] = told(oos) | {"folds": folds, "dsr": round(stats.deflated_sharpe(d, trials), 4)}
            rec["holdout"] = told(new) | {"variant": chosen}
            many = [v for v in variants.values() if (t[v, T["exit_s"]] * 1000 < sealed).sum() >= 50]
            if many:
                rec["spa_p"] = round(stats.spa(np.array([stats.daily((t[v, T["exit_s"]] * 1000).astype("i8"), net[v], lo_ms, sealed) for v in many]), runs=500), 4)
            rec["verdict"] = evaluate.judge({**rec, "walk_forward": rec.get("walk_forward") or {"trades": 0}})
            records.append(rec)
            configs[name] = P.settings(variants, t, net)
            save[f"{name}_BASE"] = base
            wf = np.concatenate([oos if oos is not None else np.empty(0, int), new]).astype(int)
            if len(wf):
                save[f"{name}_WF"] = wf
    rows = np.unique(np.concatenate(list(save.values()))) if save else np.empty(0, int)
    return k, records, configs, t[rows], net[rows], {n: np.searchsorted(rows, v) for n, v in save.items()}


def assess(directory, processes=3):
    from . import scalper_report as P
    from .books import low_priority
    sys.stdout.reconfigure(encoding="utf-8")
    low_priority()
    checked, days = merge(directory)
    bad = {c: int(n) for c, n in zip(CHECKS, checked[1:]) if n}
    trials = P.EARLIER_TRIALS + len(SETUPS) * len(WAYS) * len(FILTERS) * len(CFG)
    ev = np.load(Path(directory) / "tape-patterns" / "events.npy")
    print(days, "days,", len(ev), "events,", int(checked[0]), "read again, failed:", bad or "none", flush=True)
    done = {}
    with ProcessPoolExecutor(int(processes), initializer=low_priority) as pool:
        for f in as_completed([pool.submit(_setup, str(directory), k, trials) for k in range(len(SETUPS))]):
            got = f.result()
            done[got[0]] = got[1:]
            print(SETUPS[got[0]], len(got[3]), "trades kept", flush=True)
    records, configs, t, net, save, n = [], {}, [], [], {}, 0
    for k in sorted(done):
        r, c, a, b, s = done[k]
        records += r
        configs |= c
        t.append(a), net.append(b)
        save |= {name: v + n for name, v in s.items()}
        n += len(a)
    np.savez_compressed(Path(directory) / "tape-pattern-trades.npz", events=ev, trades=np.concatenate(t), net=np.concatenate(net), **{f"v_{k}": v for k, v in save.items()})
    out = {"records": records, "configs": configs, "checked": int(checked[0]), "failed_checks": bad, "trials": trials, "days": days}
    (Path(directory) / "audit-tape.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")


def publish(directory, symbol="BTCUSDT"):
    from .publish_research import NOTIONAL, Store, number
    found = json.loads((Path(directory) / "audit-tape.json").read_text(encoding="utf-8"))
    if found["failed_checks"]:
        raise SystemExit("trades failed the second reading: nothing stored")
    moment = lambda s: datetime.fromtimestamp(s, timezone.utc)                                                   # noqa: E731
    with np.load(Path(directory) / "tape-pattern-trades.npz") as z, Store(STRATEGY, symbol, data.load(directory), replace=True) as store:
        ev, t, net, used = z["events"], z["trades"], z["net"], {}

        def lines():
            for key in z.files:
                if not key.startswith("v_"):
                    continue
                setup = key.split("_")[2]
                for k in z[key].tolist():
                    q, e = t[k], ev[int(t[k, 0])]
                    one = int(q[0]) * 100 + int(q[1])
                    used[one] = k
                    s = q[T["side"]]
                    yield (key[2:], one, "1s", setup, q[T["px"]], moment(e[0]), "LONG" if s > 0 else "SHORT", moment(q[T["entry_s"]]), q[T["px"]], NOTIONAL, q[T["target"]], q[T["stop"]], moment(q[T["exit_s"]]), q[T["out"]],
                           {F.GAP: "TIME", F.FLOW: "CALM"}.get(int(q[T["reason"]]), F.REASONS[int(q[T["reason"]])]), NOTIONAL * q[T["gross"]], NOTIONAL * (q[T["gross"]] - net[k]), NOTIONAL * net[k])
        store.write(lines())

        def reasons():
            for one, k in sorted(used.items()):
                e = ev[int(t[k, 0])]
                yield one, {"setup": SETUPS[int(e[1])], "way": WAYS[one % 100 // len(CFG)], "setting": name_of(one % 100), "side": int(t[k, T["side"]]), "tape_side": int(e[2]), "signal_ms": int(e[0] * 1000),
                            "last_stop": number(t[k, T["last_stop"]], 8), "values": {n: number(e[E[n]], 4) for n in ("speed", "volume", "share", "size", "hot", "book", "trend", "range_bp")}, "checks": list(CHECKS)}
        store.explain(reasons())
        store.settings(found["records"], found["configs"])


if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] not in ("shapes", "trades", "assess", "publish"):
        raise SystemExit(__doc__)
    {"shapes": shapes, "trades": run_days, "assess": assess, "publish": publish}[sys.argv[1]](*sys.argv[2:])
