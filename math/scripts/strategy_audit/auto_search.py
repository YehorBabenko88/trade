"""Looks by itself for the conditions under which a strategy could earn, and only among combinations that nobody has tried.

    python -m strategy_audit.auto_search run <directory> [minutes]     (search/state.json, search/tests.json; goes on where it stopped)
    python -m strategy_audit.auto_search publish <directory>           (POSTGRES_DSN; ``auto_search 1.0``)

The service of the hypotheses calls it in its pauses while ``due`` says that something is new. Written before any result was looked at.

A COMBINATION is an entry (a method of any journal, a hypothesis of the engine, or simply every four hours), up to three CONDITIONS and
an EXIT. Conditions: the parameters of ``winners_losers``, every mathematical word (as it is, and signed to the trade), every formula of the
hypothesis engine; each in five pieces. Exits: the strategy's own, fixed distances with a stop or until liquidation, a trailing stop, and a
long and a short together (``run_pairs``), entered at the open of the minute AFTER the entry of the strategy, a pair at the next quarter of an hour.
NOTHING TWICE. Entries, conditions and exits carry numbers in order of their appearance. What was compared is remembered as "block x has seen the
first n conditions"; a later look takes only the newer ones. New words, formulas, hypotheses, strategies and exits come by themselves.
When nothing is new, nothing is computed.
NOT EVERYTHING. Of every method: all exits without a condition; the ``EXITS`` best with every single condition; the ``PARENTS`` best conditions
of each with every second one; the best two with every third one; and changed distances around the best two combinations.
THE SEARCH sees entries whose 30 days end before 2024. Its measure is the t-value of weekly sums less ``PRICE`` per condition; at least
``LEAST_TRADES`` trades in ``LEAST_WEEKS`` weeks and a profit in both halves.
LUCK. The same search runs on the same trades with their results moved along the time. When everything new was compared, combinations that are better than the best
of luck WITH THE SAME KIND OF EXIT, and only those, go to the test: at most ``FINAL``, trading at different moments. If there is none, nothing is tested
and nothing is told. (Until the first look was over there was one bar for all exits. Trades without a stop, nearly all of which win, set it at 13 for
everybody; the rule was changed before anything had been tested on 2024-2025.)
THE TEST looks once at 2024-2025. Confirmed: one-sided p of the weekly results <= .05 / (k (k + 1)) / ``FINAL`` in the k-th test, so that the
chance of ever confirming one false combination stays below 5 % however long the service runs. 2026 is only shown; "profitable" needs a profit there too.
Trades after the day of the test are counted apart (``fresh``). The methods themselves were written by people who had seen those years: only fresh trades are beyond doubt.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from pathlib import Path

import numpy as np

from . import adapter_maker, data, engine, evaluate, hypothesis_language as hl, run_pairs as rp, run_situations as rs, stats, winners_losers as W
from .engine import njit
from .seconds import pace

STRATEGY = ("auto_search", "1.0")
SEARCH_END, CHECK_END = evaluate.ms("2024-01-01"), evaluate.ms(evaluate.HOLDOUT)
HORIZON, WEEK, GAP = W.HORIZON, W.WEEK, evaluate.EMBARGO_MS
LEAST_TRADES, LEAST_WEEKS, PRICE, ALIKE = 100, 26, .15, .5
EXITS, PARENTS, PARENT_T, KEEP, FINAL, LEVEL = 3, 5, 2.0, 12, 10, .05
SAMPLE = 40_000                      # entries of a method that the search looks at, drawn by lot
PIECES = (-.6, -.2, .2, .6)          # of a word: it is a place between -1 and 1
DAYS, QUARTER = 1440, 15
FAILED = 4 * 3600
STORED = 1_000


def exits():
    """The exits everything begins with, in order of their numbers: new ones are only ever added at the end."""
    out = [("OWN",)]
    out += [("FIX", tp, sl, hold) for tp in (.005, .01, .02, .04, 0) for sl in (.005, .01, .02) for hold in (240, DAYS, 7 * DAYS)]
    out += [("FIX", 0, 0, hold) for hold in (60, 240, DAYS)]
    out += [("LIQ", tp, lev, 30 * DAYS) for tp in (.005, .01, .02) for lev in (10, 25)]
    out += [("TRAIL", d, 7 * DAYS) for d in (.005, .01, .02)]
    out += [("PAIR", tp, sl, lev, hedge) for tp in (.005, .01, .02) for sl, lev, hedge in ((.005, 0, "BOTH"), (.005, 0, "TRAIL"), (.01, 0, "ADD"), (0, 10, "BOTH"), (0, 10, "EVEN"), (0, 10, "REOPEN"))]
    return out


def around(e):
    """The same exit with other distances."""
    out, near = [], lambda v: [round(v * f, 5) for f in (.7, 1.4)]               # noqa: E731
    if e[0] == "FIX":
        _, tp, sl, hold = e
        out = [("FIX", x, sl, hold) for x in near(tp) if tp] + [("FIX", tp, x, hold) for x in near(sl) if sl] + [("FIX", tp, sl, int(hold * f)) for f in (.5, 2)]
    elif e[0] == "LIQ":
        out = [("LIQ", x, e[2], e[3]) for x in near(e[1])] + [("LIQ", e[1], x, e[3]) for x in (5, 50)]
    elif e[0] == "TRAIL":
        out = [("TRAIL", x, e[2]) for x in near(e[1])]
    elif e[0] == "PAIR":
        _, tp, sl, lev, hedge = e
        out = [("PAIR", x, sl, lev, hedge) for x in near(tp)] + [("PAIR", tp, x, lev, hedge) for x in near(sl) if sl] + [("PAIR", tp, sl, lev, h) for h in ("BOTH", "HALF", "TRAIL") if h != hedge]
    return out


# ------------------------------------------------------------------ results of an exit

@njit(cache=True)
def _trail(t, o, h, l, c, fund, i, side, far, hold, market):
    out, last, left = np.full(len(i), np.nan), np.zeros(len(i), np.int64), np.full(len(i), np.nan)
    n = len(c)
    for k in range(len(i)):
        s, a = side[k], i[k]
        if a >= n:
            continue
        px = best = o[a]
        paid, stop, j = 0.0, px * (1 - s * far), a
        while True:
            if j > a and fund[j] == fund[j]:
                paid += s * fund[j] * o[j] / px
            price = 0.0
            if j > a and (o[j] - stop) * s <= 0:
                price = o[j]
            elif ((l[j] if s > 0 else h[j]) - stop) * s <= 0:
                price = stop
            elif j == n - 1 or t[j + 1] - t[a] >= hold * 60_000:
                price = c[j]
            if price > 0:
                out[k] = (price / px - 1) * s - market * (1 + price / px) - paid
                last[k], left[k] = j, price
                break
            best = max(best, h[j]) if s > 0 else min(best, l[j])
            stop = best * (1 - s * far)
            j += 1
    return out, last, left


class Prices:
    def __init__(self, m, keep=None):
        self.m, self.market, self.keep, self.pairs = m, rs.Market(m), keep, {}
        self.quarters = np.flatnonzero(m["t"] % (QUARTER * data.MIN) == 0)

    def pair(self, e):
        """(net, last row) of the pair opened at every quarter of an hour: the same for all methods, so it is simulated once and kept."""
        if e in self.pairs:
            return self.pairs[e]
        t, at = self.m["t"], self.quarters
        net, last, old = np.full(len(at), np.nan), np.zeros(len(at), "i8"), 0
        file = self.keep and self.keep / ("pair-" + "-".join(map(str, e[1:])) + ".npz")
        if file and file.exists():
            with np.load(file) as z:
                old = int(np.searchsorted(z["t"], z["until"] - 8 * DAYS * data.MIN))         # what was still open is simulated again
                if old <= len(at) and np.array_equal(z["t"][:old], t[at[:old]]):
                    net[:old], last[:old] = z["net"][:old], np.searchsorted(t, z["last"][:old])
                else:
                    old = 0
        for a in range(old, len(at), 20_000):
            pace()
            out, _ = rp.run(self.m, at[a:a + 20_000], ("MARKET", 0.0, *e[1:]), cap=7 * DAYS)
            net[a:a + 20_000], last[a:a + 20_000] = out[:, 2], out[:, 0].astype("i8")
        if file and old < len(at) - 100:
            part = file.with_suffix(".part.npz")
            np.savez(part, t=t[at], until=t[-1], net=net, last=t[last])
            os.replace(part, file)
        self.pairs[e] = net, last
        return self.pairs[e]

    def result(self, e, fill, side, own):
        """(net result, last minute row) of the exit for entries whose minute is ``fill``."""
        return own if e[0] == "OWN" else self.closed(e, fill, side)[:2]

    def closed(self, e, fill, side):
        """(net result, last minute row, exit price) of an exit that is not the strategy's own; a pair has no single price."""
        i = np.minimum(fill + 1, len(self.m["t"]) - 1)                            # the entry of the strategy is known by then, whatever its journal called it
        if e[0] == "TRAIL":
            m = self.m
            return _trail(m["t"], m["o"], m["h"], m["l"], m["c"], m["funding"], i, side.astype("i8"), e[1], e[2], rp.MARKET)
        if e[0] == "PAIR":
            net, last = self.pair(tuple(e))
            k = np.searchsorted(self.quarters, i)
            ok = k < len(net)
            k = np.minimum(k, len(net) - 1)
            ok &= self.m["t"][self.quarters[k]] - self.m["t"][i] < QUARTER * data.MIN        # no pair over a gap of the data
            return np.where(ok, net[k], np.nan), last[k], None
        q = {"fill": i, "side": side.astype("i8"), "px": self.m["o"][i], "rests": False}
        tp, stop, hold = (e[1] or 100.0), (1 / e[2] - rp.MAINTENANCE if e[0] == "LIQ" else e[2]), e[3]
        j, why, price = self.market.exits(q, ((tp, stop, hold),))
        j, why, price = j[:, 0].astype("i8"), why[:, 0], price[:, 0]
        if e[0] == "LIQ":
            price = np.where(why == engine.SL, q["px"] * (1 - q["side"] / e[2]), price)
        return self.market.result(q, j, why, price)[1], j, price


# ------------------------------------------------------------------ what there is

def folder(directory):
    out = Path(directory) / "search"
    out.mkdir(parents=True, exist_ok=True)
    return out


def sources(directory):
    """Files that hold entries, parameters, words and formulas."""
    d = Path(directory)
    return [f for f in (*sorted((d / "journal").glob("*.npz")), d / "winners-inputs.npz", d / "hypotheses/atoms.npz", d / "hypotheses/made-atoms.npz", d / "hypotheses/entries.npz",
                        d / "outside/atoms.npz", d / "footprint-atoms.npz", d / "news-atoms.npz", d / "economy-atoms.npz") if f.exists()]


def print_of(directory):
    text = json.dumps([exits(), [(f.name, f.stat().st_mtime_ns) for f in sources(directory)]])
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def load(directory):
    f = folder(directory) / "state.json"
    if f.exists():
        return json.loads(f.read_text(encoding="utf-8"))
    return {"conditions": [], "exits": [], "methods": {}, "luck": {}, "campaigns": [], "done": None, "failed": 0, "few": 0}


def tests_of(directory):
    f = folder(directory) / "tests.json"
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else []


def put(path, value):
    part = path.with_suffix(".part")
    part.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    data.replace(part, path)


def due(directory, now=time.time):
    """Something is new, or the last look was not finished. Costs nothing."""
    if not (Path(directory) / "winners-inputs.npz").exists():
        return False
    state = load(directory)
    return now() - state["failed"] >= FAILED and state["done"] != print_of(directory)


def wanted(methods, known):
    """Moments whose parameters the monthly table of ``winners_losers`` does not hold: every four hours, the hypotheses, and journals
    that appeared after it (without parameters their conditions would count as tried although nothing was seen)."""
    keys = [q["fill"] * 2 + (q["side"] > 0) for q in methods.values() if q["source"][0] in ("clock", "math_hypotheses")]
    later = np.unique(np.concatenate([q["fill"] * 2 + (q["side"] > 0) for q in methods.values()]))
    return np.unique(np.concatenate([*keys, np.setdiff1d(later, known)]))


def extra(directory, m, want):
    """(keys, parameters, names) for the entries ``wanted``. Only missing ones are calculated."""
    file = folder(directory) / "extra.npz"
    key, x, names = np.zeros(0, "i8"), None, None
    if file.exists():
        with np.load(file) as z:
            if (z["key"][-1] // 2 < len(m["t"])) and np.array_equal(m["t"][z["key"] // 2], z["at"]):                 # else the minutes were counted anew
                key, x, names = z["key"], z["x"], z["names"].tolist()
    missing = np.setdiff1d(want, key)
    if len(missing) > (600 if len(key) else 0):                                  # a few weeks without parameters do no harm
        part = folder(directory) / "extra-new.npz"
        W.inputs(directory, missing, part)
        with np.load(part) as z:
            if names is not None and z["names"].tolist() != names:
                file.unlink()
                return extra(directory, m, want)
            names, key, x = z["names"].tolist(), np.concatenate([key, z["key"]]), z["x"] if x is None else np.concatenate([x, z["x"]])
        order = np.argsort(key)
        key, x = key[order], x[order]
        whole_ = file.with_name("extra.part.npz")
        np.savez(whole_, key=key, x=x, names=np.array(names), at=m["t"][key // 2])
        os.replace(whole_, file)
        part.unlink()
    return key, x, names


def rare(enter, until=SEARCH_END - HORIZON - GAP):
    old = enter[enter < until]
    return len(old) < LEAST_TRADES * 2 or len(np.unique(old // WEEK)) < LEAST_WEEKS


def pools(methods):
    """{name: columns} of the methods of one journal that are too rare to be searched alone, taken together; and the names that went in.
    The formulas of the engine go together by the round that found them: a finished round never changes, so its pool is searched once.
    Chosen by their number of entries before the search ends, never by results. One moment and side counts once."""
    groups = {}
    for name, q in methods.items():
        if q["source"][0] != "clock" and rare(q["enter"]):
            short = W.SHORT.get(q["source"][0], "UT" if q["source"][0] == "untouched_levels" else q["source"][0][:4].upper())
            groups.setdefault(f"POOL_MATH_{name.split('_')[2]}" if q["source"][0] == "math_hypotheses" else f"POOL_{short}", []).append(name)
    out, used = {}, set()
    for pool, names in groups.items():
        if len(names) < 2:
            continue
        parts = [methods[n] for n in names]
        q = {k: np.concatenate([p[k] for p in parts]) for k in ("fill", "side", "enter", "leave", "net", "variant", "id", "price", "gross", "reason") if all(k in p for p in parts)}
        variants = parts[0]["variants"]
        if not all(np.array_equal(p["variants"], variants) for p in parts):      # every formula brings its own names
            shift = np.cumsum([0] + [len(p["variants"]) for p in parts[:-1]])
            q["variant"], variants = q["variant"] + np.repeat(shift, [len(p["enter"]) for p in parts]), np.concatenate([p["variants"] for p in parts])
        cut = np.searchsorted(np.sort(q["enter"]), (SEARCH_END, CHECK_END))
        order = np.lexsort((q["id"], q["variant"], q["side"], q["enter"]))                       # later entries must not change which ones stand for the earlier
        k = np.concatenate([p[W.by_lot(q["enter"][p], q["side"][p])] for p in np.split(order, cut)])
        if not rare(q["enter"][k]):
            out[pool] = {"source": parts[0]["source"], "variants": variants, **{c: v[k] for c, v in q.items()}}
            used.update(names)
    return out, used


class World:
    """Entries of all methods and everything known at them."""

    def __init__(self, directory):
        d = Path(directory)
        self.m = m = data.load(directory)
        self.prices, self.last = Prices(m, folder(directory)), int(m["t"][-1])
        adapter_maker.register(adapter_maker.load(directory))
        cuts = (SEARCH_END, CHECK_END)
        self.methods = {k: v for k, v in W.trades_of(directory, m, cuts).items() if v["source"][0] != "math_hypotheses"}         # that journal shows only what did well in the test years
        i = rp.slots(m)
        key = np.sort(np.concatenate([i * 2, i * 2 + 1]))
        fill, side = key // 2, np.where(key % 2 == 1, 1, -1)
        self.methods["CLOCK"] = {"source": ("clock", "1.0"), "fill": fill, "side": side, "enter": m["t"][fill], "variant": np.zeros(len(fill), "i8"), "variants": np.array(["EVERY_4H"]),
                                 "id": key, "net": np.full(len(fill), np.nan), "leave": m["t"][fill]}
        self.words = {}
        for f, prefix in ((d / "hypotheses/atoms.npz", ""), (d / "hypotheses/made-atoms.npz", ""), (d / "outside/atoms.npz", ""), (d / "footprint-atoms.npz", ""), (d / "news-atoms.npz", ""), (d / "economy-atoms.npz", "")):
            if f.exists():
                with np.load(f) as z:
                    when, atoms = m["t"][z["fill"]], z["atoms"]
                    self.words.update({prefix + w: (when, a) for w, a in zip(z["words"].tolist(), atoms)})
        f = d / "hypotheses/entries.npz"
        if f.exists():
            with np.load(f) as file:
                z = {k: file[k] for k in file.files}
                for k, name in enumerate(z["names"].tolist()):
                    q = z["who"] == k
                    fill = np.searchsorted(m["t"], z["enter"][q])
                    ok = (fill < len(m["t"]) - 1) & (m["t"][np.minimum(fill, len(m["t"]) - 1)] == z["enter"][q])
                    n = int(ok.sum())
                    self.methods[f"MATH_{name}"] = {"source": ("math_hypotheses", "1.0"), "fill": fill[ok], "side": z["side"][q][ok].astype("i8"), "enter": z["enter"][q][ok], "leave": z["leave"][q][ok],
                                                    "net": z["net"][q][ok], "variant": np.zeros(n, "i8"), "variants": np.array([f"{name}_BASE"]), "id": np.arange(n)}
                    self.words[f"FORMULA.{name}"] = (z["when"], z["values"][k])
        together, self.pooled = pools(self.methods)
        self.methods.update(together)
        with np.load(d / "winners-inputs.npz") as z:
            first = z["key"], z["x"]
            self.inputs = z["names"].tolist()
        key, x, names = extra(directory, m, wanted(self.methods, first[0]))
        self.tables = [first, (key, x)]
        if names != self.inputs:
            raise ValueError("parameters of two versions")
        self.conditions = [*self.inputs, *self.words, *(f"{w}*" for w in self.words)]       # "*": signed to the trade
        self.edges = {}

    def rows(self, name, lo=None, hi=None, sample=None):
        """Entries of the method in [lo, hi) as columns."""
        q = self.methods[name]
        k = np.flatnonzero((q["enter"] >= (lo or 0)) & (q["enter"] < (hi or 2 ** 62)) & (q["fill"] < len(self.m["t"]) - 2))
        if sample and len(k) > sample:
            k = np.sort(np.random.default_rng(20261231).permutation(k)[:sample])
        return {"at": k, **{c: q[c][k] for c in ("fill", "side", "enter", "leave", "net", "variant", "id")}}

    def values(self, r, names):
        """(entries, names) of what was known at the entries."""
        out = np.full((len(r["fill"]), len(names)), np.nan, "f4")
        plain = [k for k, n in enumerate(names) if n in self.inputs]
        if plain:
            columns, want = [self.inputs.index(names[k]) for k in plain], r["fill"] * 2 + (r["side"] > 0)
            for key, x in self.tables:
                at = np.minimum(np.searchsorted(key, want), len(key) - 1)
                hit = np.flatnonzero(key[at] == want)
                out[np.ix_(hit, plain)] = x[at[hit]][:, columns]
        seen, t = {}, self.m["t"][r["fill"]]
        for k, n in enumerate(names):
            w = n.rstrip("*")
            if w not in self.words:
                continue
            when, v = self.words[w]
            if id(when) not in seen:
                at = np.searchsorted(when, t, side="right") - 1
                seen[id(when)] = np.maximum(at, 0), (at >= 0) & (t - when[np.maximum(at, 0)] <= 1_800_000)
            at, ok = seen[id(when)]
            out[ok, k] = v[at[ok]] * (r["side"][ok] if n.endswith("*") else 1)
        return out

    def cut(self, x, names, edges=None):
        """(pieces of the values, inner edges): edges of parameters and formulas from the entries themselves, of words fixed."""
        if edges is None:
            edges = W.edges_of(x, names)
            for k, n in enumerate(names):
                if n not in self.inputs and not n.startswith("FORMULA."):
                    edges[k] = PIECES
        return W.codes_of(x, edges), edges


# ------------------------------------------------------------------ comparison

@njit(cache=True)
def _tvalues(codes, y, week, weeks, half, trades, active):
    """``codes``: (F, entries) in order of time. t of the weekly sums of every piece, -inf without enough trades or without a profit in both
    halves; number of trades. Piece 0, "not known", is no condition."""
    F, n = codes.shape
    pieces = W.FIFTHS + 1
    t, many = np.full((F, pieces), -np.inf), np.zeros((F, pieces), np.int64)
    for f in range(F):
        now, some = np.zeros(pieces), np.zeros(pieces, np.int64)
        total, square, first, busy = np.zeros(pieces), np.zeros(pieces), np.zeros(pieces), np.zeros(pieces, np.int64)
        last = -1
        for i in range(n + 1):
            if i == n or week[i] != last:
                for c in range(1, pieces):
                    if some[c]:
                        total[c] += now[c]
                        square[c] += now[c] ** 2
                        busy[c] += 1
                        many[f, c] += some[c]
                        if last < half:
                            first[c] += now[c]
                        now[c], some[c] = 0.0, 0
                if i == n:
                    break
                last = week[i]
            c = codes[f, i]
            now[c] += y[i]
            some[c] += 1
        for c in range(1, pieces):
            if many[f, c] >= trades and busy[c] >= active and first[c] > 0 and total[c] - first[c] > 0:
                mean = total[c] / weeks
                spread = square[c] / weeks - mean * mean
                if spread > 1e-18:
                    t[f, c] = mean / np.sqrt(spread / weeks)
    return t, many


def tvalues(codes, y, week, weeks, trades=LEAST_TRADES, active=LEAST_WEEKS):
    """The halves are the first and the second half of these entries."""
    half = int(week[len(week) // 2]) if len(week) else 0
    return _tvalues(np.ascontiguousarray(codes), y, week, weeks, half, trades, active)


def whole(y, week, weeks):
    """(t with the conditions of a find or -inf, plain t, trades) of all entries together."""
    ok = np.isfinite(y)
    t, _ = tvalues(np.ones((1, int(ok.sum())), "u1"), y[ok], week[ok], weeks)
    x = np.bincount(week[ok], y[ok], weeks)
    plain = float(x.mean() / x.std() * np.sqrt(weeks)) if x.std() > 1e-12 and ok.sum() >= LEAST_TRADES else -np.inf
    return float(t[0, 1]), plain, int(ok.sum())


class Method:
    """The look at one method, on its real results or on moved ones. ``memory`` is what was compared before; it is changed in place."""

    def __init__(self, world, name, memory, state, moved, shared=None):
        self.w, self.name, self.memory, self.state, self.shared = world, name, memory, state, {} if shared is None else shared
        self.r = r = world.rows(name, hi=SEARCH_END - HORIZON - GAP, sample=SAMPLE)
        n = len(r["fill"])
        self.week = ((r["enter"] - r["enter"][0]) // WEEK).astype("i8") if n else np.zeros(0, "i8")
        self.weeks = int(self.week[-1]) + 1 if n else 0
        self.shift = int(np.random.default_rng(int(hashlib.sha256(name.encode()).hexdigest()[:8], 16)).integers(n // 4, max(n // 4 + 1, 3 * n // 4))) if moved else 0
        self.y, self.codes, self.tried = {}, None, 0

    def result(self, e):
        e = tuple(e)
        if e not in self.y:
            if e not in self.shared:                                             # the look at luck needs the same results, in another order
                pace()
                result, last = self.w.prices.result(e, self.r["fill"], self.r["side"], (self.r["net"], None))
                settled = self.r["leave"] if e[0] == "OWN" else self.w.m["t"][last] + data.MIN
                self.shared[e] = np.where(settled <= SEARCH_END - GAP, result, np.nan)
            self.y[e] = np.roll(self.shared[e], self.shift)
        return self.y[e]

    def pieces(self):
        if self.codes is None and "pieces" in self.shared:
            self.codes, self.edges = self.shared["pieces"]
        if self.codes is None:
            names = self.state["conditions"]
            there = [n for n in names if n in self.w.inputs or n.rstrip("*") in self.w.words]
            pace()
            x = self.w.values(self.r, there)
            c, e = self.w.cut(x, there)
            self.codes, self.edges = np.zeros((len(names), len(x)), "u1"), np.full((len(names), W.FIFTHS - 1), np.inf)
            place = {n: k for k, n in enumerate(names)}
            at = [place[n] for n in there]
            self.codes[at], self.edges[at] = c.T, e
            if len(set(self.r["side"].tolist())) < 2:                            # one direction: the signed words say the same
                self.codes[[k for k, n in enumerate(names) if n.endswith("*")]] = 0
            self.shared["pieces"] = self.codes, self.edges
        return self.codes

    def block(self, e, given):
        """The exit ``e`` with the conditions ``given`` and one more: only those that this block has not seen."""
        key = json.dumps([e, given])
        seen = self.memory["blocks"].setdefault(key, {"seen": 0, "best": []})
        last = len(self.state["conditions"])
        if seen["seen"] < last:
            pace()
            codes, y = self.pieces(), self.result(e)
            ok = np.isfinite(y)
            for f, piece in given:
                ok &= codes[f] == piece
            new = np.arange(seen["seen"], last)
            if ok.sum() >= LEAST_TRADES:
                k = np.flatnonzero(ok)
                t, n = tvalues(codes[new[0]:][:, k], y[k], self.week[k], self.weeks)
                self.tried += int((n[:, 1:] >= LEAST_TRADES).sum())
                used = {f for f, _ in given}
                for v in np.argsort(-t, axis=None)[:KEEP * 3]:
                    f, piece = np.unravel_index(v, t.shape)
                    if np.isfinite(t[f, piece]) and int(new[f]) not in used:
                        seen["best"].append([round(float(t[f, piece]), 3), int(new[f]), int(piece), int(n[f, piece])])
                seen["best"] = sorted(seen["best"], reverse=True)[:KEEP]
            seen["seen"] = last
        return seen["best"]

    def look(self):
        """Everything of this method that is new. Fills ``memory['best']``: [score, t, exit, conditions with their edges, trades]."""
        mem, out = self.memory, {}
        for e in self.state["exits"][mem["exits"]:]:
            t, plain, n = whole(self.result(e), self.week, self.weeks)
            self.tried += 1
            mem["plain"].append([None if not np.isfinite(plain) else round(plain, 3), None if not np.isfinite(t) else round(t, 3), n])
        mem["exits"] = len(self.state["exits"])
        order = sorted((k for k, v in enumerate(mem["plain"]) if v[0] is not None), key=lambda k: -mem["plain"][k][0])

        def add(e, given, t, n):
            out[json.dumps([e, sorted(given)])] = [round(t - PRICE * len(given), 3), t, e, given, n]
        for k in order[:EXITS]:
            e = self.state["exits"][k]
            if mem["plain"][k][1] is not None:
                add(e, [], mem["plain"][k][1], mem["plain"][k][2])
            second = []
            for t, f, piece, n in self.block(e, []):
                add(e, [[f, piece]], t, n)
            for t, f, piece, _ in [b for b in self.block(e, []) if b[0] >= PARENT_T][:PARENTS]:
                for u, g, other, n in self.block(e, [[f, piece]]):
                    add(e, [[f, piece], [g, other]], u, n)
                    second.append((u, [[f, piece], [g, other]]))
            if second and max(second)[0] >= PARENT_T + 1:
                pair = max(second)[1]
                for u, g, other, n in self.block(e, pair):
                    add(e, [*pair, [g, other]], u, n)
        for _, t, e, given, _ in sorted(out.values(), key=lambda v: -v[0])[:2]:
            key = json.dumps([e, given])
            if key not in mem["around"]:
                got = []
                for x in around(e):
                    y, ok = self.result(x), np.ones(len(self.week), bool)
                    for f, piece in given:
                        ok &= self.pieces()[f] == piece
                    u, _, n = whole(np.where(ok, y, np.nan), self.week, self.weeks)
                    self.tried += 1
                    if np.isfinite(u):
                        got.append([x, round(u, 3), n])
                mem["around"][key] = got
        for key, got in mem["around"].items():
            for x, u, n in got:
                add(x, json.loads(key)[1], u, n)
        best = sorted(out.values(), key=lambda v: -v[0])[:KEEP]
        if any(b[3] for b in best):
            self.pieces()                                                        # the bounds of the pieces are kept with what was found
        mem["best"] = [[*b[:3], [[*c, [v if np.isfinite(v) else None for v in self.edges[c[0]].tolist()]] for c in b[3]], b[4]] for b in best]
        mem["tried"] += self.tried
        return self.tried


def fresh_memory(signature):
    return {"signature": signature, "exits": 0, "plain": [], "blocks": {}, "around": {}, "best": [], "tried": 0}


def signature(world, name):
    r = world.rows(name, hi=SEARCH_END - HORIZON - GAP)
    data_rows = np.column_stack([r["enter"], r["leave"], r["side"], np.nan_to_num(r["net"]) * 1e6]).astype("i8")
    return hashlib.sha256(b"closed-before-boundary-v1" + data_rows.tobytes()).hexdigest()[:16], len(r["enter"]), len(np.unique(r["enter"] // WEEK))


def finished(mem, state):
    """Nothing new for this method: all exits seen, and every block it would open has seen all conditions."""
    return mem.get("upto") == [len(state["exits"]), len(state["conditions"])]


# ------------------------------------------------------------------ the test

def chosen(world, name, e, given, lo=None, hi=None, settled_by=None):
    """Entries of a combination in [lo, hi) with result and last minute."""
    r = world.rows(name, lo, hi)
    ok = np.ones(len(r["fill"]), bool)
    names = [c[0] for c in given]
    if names and len(ok):
        x = world.values(r, names)
        edges = np.array([[np.inf if v is None else v for v in c[2]] for c in given], "f8")
        ok = (W.codes_of(x, edges) == np.array([c[1] for c in given])).all(1)
    r = {k: v[ok] for k, v in r.items()}
    leave = np.minimum(np.searchsorted(world.m["t"], r["leave"], side="right") - 1, len(world.m["t"]) - 1)
    y, last = world.prices.result(tuple(e), r["fill"], r["side"], (r["net"], leave)) if len(r["fill"]) else (np.zeros(0), np.zeros(0, "i8"))
    ok = np.isfinite(y)
    if settled_by is not None:
        settled = r["leave"] if e[0] == "OWN" else world.m["t"][last] + data.MIN
        ok &= settled <= settled_by
    return {k: v[ok] for k, v in r.items()}, y[ok], last[ok]


def told(r, y):
    if not len(y):
        return {"trades": 0}
    lo, hi = stats.ratio_interval(r["enter"] // WEEK, y, block=4)
    b = evaluate._bps
    year = 1970 + r["enter"].astype("datetime64[ms]").astype("datetime64[Y]").astype(int)
    return {"trades": len(y), "win_rate": round(float((y > 0).mean()), 4), "net_bps": b(y.mean()), "net_ci": [b(lo), b(hi)], "years": {int(v): [int((year == v).sum()), b(y[year == v].mean())] for v in np.unique(year)}}


def weekly_p(r, y, lo, hi):
    from scipy.stats import t as student
    x = np.bincount(((r["enter"] - lo) // WEEK).astype("i8"), y, int((hi - 1 - lo) // WEEK) + 1)
    if len(y) < 20 or x.std() == 0:
        return 1.0, 0.0
    t = x.mean() / (x.std(ddof=1) / np.sqrt(len(x)))
    return float(student.sf(t, len(x) - 1)), float(t)


def needed(k):
    return LEVEL / (k * (k + 1)) / FINAL


def judged(world, one):
    """Periods of a stored combination on the newest data. The look at 2024-2025 that counts is the first one: it is kept."""
    e, given = one["exit"], one["conditions"]
    parts = {"search": (None, SEARCH_END - HORIZON - GAP, SEARCH_END - GAP),
             "check": (SEARCH_END, CHECK_END - HORIZON - GAP, CHECK_END - GAP),
             "sealed": (CHECK_END, None, None), "fresh": (one["made_ms"], None, None)}
    out = {}
    for part, (lo, hi, settled_by) in parts.items():
        r, y, _ = chosen(world, one["method"], e, given, lo, hi, settled_by)
        out[part] = told(r, y)
        if part == "check":
            p, t = weekly_p(r, y, lo, hi)
            out[part] |= {"p": p, "t": round(t, 2)}
    return out


def verdict(one):
    c, s = one["check"], one["sealed"]
    if c["trades"] < 50:
        return stats.VERDICTS[2]
    if one["confirmed"] and (s.get("net_bps") or 0) > 0:
        return stats.VERDICTS[0]
    return stats.VERDICTS[1] if (c["net_ci"][1] or 0) < 0 else stats.VERDICTS[3]


def bars(state):
    """The best of luck for every kind of exit."""
    out = {}
    for v in state["luck"].values():
        for b in v["best"]:
            out[b[2][0]] = max(out.get(b[2][0], 0.0), b[0])
    return out


def ranked(state):
    """(how many times better than the best of luck with this kind of exit, find, method, that bar), the best first. Luck that found nothing of the kind: the highest bar."""
    bar = bars(state)
    top = max(bar.values(), default=0.0)
    all_ = ((b, name, bar.get(b[2][0], top)) for name, v in state["methods"].items() for b in v["best"])
    return sorted(((b[0] / max(limit, .1), b, name, limit) for b, name, limit in all_), key=lambda x: -x[0])


def candidates(world, state, before):
    """Better than the best of luck, never tested, at different moments."""
    names, known, out = state["conditions"], {json.dumps([x["method"], x["exit"], sorted([c[0], c[1]] for c in x["conditions"])]) for x in before}, []
    before = [x for x in before if x["method"] in world.methods]
    held = [set((chosen(world, x["method"], x["exit"], x["conditions"], None, SEARCH_END)[0]["enter"] // 14_400_000).tolist()) for x in before]
    for times, (score, t, e, given, _), name, bar in ranked(state):
        if times <= 1:
            break
        if name not in world.methods:
            continue
        given = [[names[c[0]], c[1], c[2]] for c in given]
        if json.dumps([name, e, sorted([c[0], c[1]] for c in given)]) in known:
            continue
        mine = set((chosen(world, name, e, given, None, SEARCH_END)[0]["enter"] // 14_400_000).tolist())
        if any(len(mine & h) >= ALIKE * max(1, min(len(mine), len(h))) for h in held):
            continue
        held.append(mine)
        out.append({"method": name, "exit": e, "conditions": given, "score": score, "t": t, "bar": bar})
        if len(out) == FINAL:
            break
    return out


# ------------------------------------------------------------------ the service

def run(directory, minutes=25, log=print):
    """Goes on with the search for so many minutes; when everything new was compared, tests and publishes. Returns whether it is finished."""
    began, until, now = time.time(), time.time() + 60 * float(minutes), print_of(directory)
    state = load(directory)
    world = World(directory)
    file = folder(directory) / "state.json"
    news = {"conditions": [c for c in world.conditions if c not in set(state["conditions"])], "exits": [e for e in map(list, exits()) if e not in state["exits"]], "methods": []}
    state["conditions"] += news["conditions"]
    state["exits"] += news["exits"]
    few, todo = 0, []
    for name in world.methods:
        sign, n, weeks = signature(world, name)
        if n < LEAST_TRADES * 2 or weeks < LEAST_WEEKS:
            few += name not in world.pooled                                      # those are searched together with others of their journal
            continue
        old = state["methods"].get(name)
        if old is None or old["signature"] != sign:
            news["methods"].append(name)
            state["methods"][name], state["luck"][name] = fresh_memory(sign), fresh_memory(sign)
        if not (finished(state["methods"][name], state) and finished(state["luck"][name], state)):
            todo.append(name)
    state["few"] = few
    if any(news.values()):
        last = state["campaigns"][-1] if state["campaigns"] else None
        if last is None or last.get("finished"):
            last = {"number": len(state["campaigns"]) + 1, "made_ms": int(time.time() * 1000), "new": {"conditions": 0, "exits": 0, "methods": 0}, "names": [], "tried": 0, "luck_tried": 0}
            state["campaigns"].append(last)
        for k, v in news.items():
            last["new"][k] += len(v)
        last["names"] = [*last["names"], *news["methods"], *[c for c in news["conditions"] if not c.endswith("*")]][:40]
    log(len(world.methods), "methods,", few, "with too few trades,", len(state["conditions"]), "conditions,", len(state["exits"]), "exits; new:", {k: len(v) for k, v in news.items()}, "; to look at:", len(todo), round(time.time() - began), "s", flush=True)
    for k, name in enumerate(todo):
        if time.time() > until:
            state["left"] = len(todo) - k
            put(file, state)
            log("goes on later:", state["left"], "methods left", flush=True)
            return False
        shared = {}
        for kind, moved in (("luck", True), ("methods", False)):
            mem = state[kind][name]
            tried = Method(world, name, mem, state, moved, shared).look()
            mem["upto"] = [len(state["exits"]), len(state["conditions"])]
            state["campaigns"][-1]["luck_tried" if moved else "tried"] += tried
        put(file, state)
        if k % 25 == 24:
            log(k + 1, "of", len(todo), round(time.time() - began), "s", flush=True)
    state["left"] = 0
    before = tests_of(directory)
    if state["campaigns"] and "bars" not in state["campaigns"][-1]:
        last = state["campaigns"][-1]
        new = candidates(world, state, before)
        number = max((x["test"] for x in before), default=0) + 1
        made = max(time.time_ns() // 1_000_000, world.last + data.MIN)
        for place, one in enumerate(new, 1):
            one |= {"name": f"AS_{number:03d}_{place:02d}", "test": number, "made_ms": made, "needed_p": needed(number)}
            one |= judged(world, one)
            one["confirmed"] = one["check"]["p"] <= one["needed_p"]
            one["verdict"] = verdict(one)
            log(one["name"], one["method"], one["exit"], [c[:2] for c in one["conditions"]], "t", one["t"], "| check", one["check"], "| 2026", one["sealed"], "|", one["verdict"], flush=True)
        before += new
        put(folder(directory) / "tests.json", before)
        last |= {"finished": int(time.time() * 1000), **nearest(state), "bars": bars(state), "tested": len(new), "confirmed": sum(x["confirmed"] for x in new)}
        log("campaign", last["number"], {k: last[k] for k in ("tried", "luck_tried", "best", "luck", "tested", "confirmed")}, flush=True)
    put(file, state)
    if "POSTGRES_DSN" in os.environ:
        publish(directory, world=world)
    state["done"], state["failed"] = now, 0                                      # last: what was not published is tried again
    put(file, state)
    return True


def say(name):
    """A word in Russian; None for a parameter, which the page knows itself."""
    w = name.rstrip("*")
    if w.startswith("FORMULA."):
        return f"формула {int(w[-6:-3])}.{int(w[-2:])} движка" + (", по сделке" if name.endswith("*") else "")
    if "." not in w and "@" not in w:
        return None
    try:
        return hl.words(w).strip("[]") + (", по сделке" if name.endswith("*") else "")
    except (KeyError, ValueError):
        return w


def nearest(state):
    """The find that stands highest above the luck of its kind."""
    best = next(iter(ranked(state)), None)
    return {"best": best[1][0] if best else None, "luck": best[3] if best else None}


def summary(state, tests):
    """What the page shows: how much was compared, what luck finds, what is new, what was tested."""
    total = lambda kind: sum(v["tried"] for v in state[kind].values())           # noqa: E731
    best, seen = [], set()
    for _, b, n, limit in ranked(state):                                         # one of every method
        if n not in seen and len(best) < 12:
            seen.add(n)
            best.append((b, n, limit))
    names = state["conditions"]
    return {"strategy": "AS_ALL", "verdict": "контроль", "methods": len(state["methods"]), "few": state["few"], "conditions": len(names), "exits": len(state["exits"]), "tried": total("methods"), "luck_tried": total("luck"),
            "left": state.get("left", 0), **nearest(state), "bars": bars(state),
            "tested": len(tests), "confirmed": sum(x["confirmed"] for x in tests), "campaigns": state["campaigns"][-12:],
            "nearest": [{"method": n, "exit": b[2], "conditions": [[names[c[0]], c[1], say(names[c[0]])] for c in b[3]], "t": b[1], "bar": limit, "trades": b[4]} for b, n, limit in best],
            "tests": [{k: x[k] for k in ("name", "method", "exit", "test", "t", "confirmed", "verdict")} | {"conditions": [[c[0], c[1], say(c[0])] for c in x["conditions"]], "check": brief(x["check"]), "sealed": brief(x["sealed"])} for x in tests[-20:]]}


def brief(x):
    return {k: x.get(k) for k in ("trades", "net_bps", "win_rate", "p")}


EXIT_WORDS = {rp.TP: "TP", rp.SL: "SL", rp.TIME: "TIME", rp.END: "END", rp.LIQ: "LIQ", rp.CLOSED: "TIME"}


def legs_of(m, e, rows, net):
    """[legs] of pairs that began at ``rows``: what was bought and sold, so that the result can be read again. They must give ``net``."""
    _, legs = rp.run(m, rows, ("MARKET", 0.0, *e[1:]), True, cap=7 * DAYS)
    out = [[] for _ in rows]
    for p, s, i, px, j, price, why, gross, got, _, stop, goal in legs.tolist():
        out[int(p)].append({"side": int(s), "enter_ms": int(m["t"][int(i)]), "price": px, "leave_ms": int(m["t"][int(j)]), "exit": price, "why": EXIT_WORDS[int(why)], "gross": gross, "net": got, "sl": stop, "tp": goal})
    for got, want in zip(out, net):
        if abs(sum(g["net"] for g in got) - want) > 1e-6:
            raise ValueError("the legs of a pair do not give its result")
    return out


def publish(directory, symbol="BTCUSDT", world=None):
    from .publish_research import NOTIONAL, Store, number
    from .journal_export import REASONS
    from .moving_report import signal
    state, tests, world = load(directory), tests_of(directory), world or World(directory)
    m, told_, records, configs = world.m, {}, [summary(state, tests)], {}
    records[0]["made_ms"] = int(time.time() * 1000)

    def rows():
        for one in tests:
            if one["method"] not in world.methods:
                continue
            r, y, last = chosen(world, one["method"], one["exit"], one["conditions"])
            now, q = judged(world, one), world.methods[one["method"]]
            rec = {**one, "strategy": one["name"], "conditions": [[*c, say(c[0])] for c in one["conditions"]], "sealed": now["sealed"], "fresh": now["fresh"], "walk_forward": one["check"], "holdout": now["sealed"], "source": q["source"][0]}
            rec["verdict"] = verdict(rec)
            records.append(rec)
            configs[one["name"]] = [{"config": k, **{c: now[k].get(c) for c in ("trades", "win_rate", "net_bps")}} for k in ("search", "check", "sealed", "fresh")]
            x = world.values(r, [c[0] for c in one["conditions"]])
            left = None if one["exit"][0] in ("OWN", "PAIR") else world.prices.closed(tuple(one["exit"]), r["fill"], r["side"])[2]
            own, kept = one["exit"][0] == "OWN", one["exit"][0] == "OWN" and "price" in q
            shown, pair = range(max(0, len(y) - STORED), len(y)), one["exit"][0] == "PAIR"
            began = world.prices.quarters[np.searchsorted(world.prices.quarters, r["fill"][shown.start:] + 1)] if pair else None
            legs = legs_of(m, one["exit"], began, y[shown.start:]) if pair else None
            for k in shown:
                i, j, s = int(r["fill"][k]) + (not own), int(last[k]), int(r["side"][k])
                if pair:
                    i = int(began[k - shown.start])
                j = max(i, j)
                # of the strategy's own exit the journal knows the gross result; the price of any other is simulated, its fees and funding are the rest
                px = float(q["price"][r["at"][k]]) if kept else float(m["o"][i])
                gross = float(q["gross"][r["at"][k]]) if kept else sum(g["gross"] for g in legs[k - shown.start]) if pair else s * (float(left[k]) / px - 1) if left is not None else float(y[k]) + 2 * rp.MARKET
                key = signal(one["name"], str(int(r["id"][k])), int(r["enter"][k]))
                told_[key] = {"signal_ms": int(r["enter"][k]), "side": s, "method": one["method"], "exit": one["exit"], "because": [[c[0], c[1], number(x[k, z], 4), say(c[0])] for z, c in enumerate(one["conditions"])],
                              "values": {}, "checks": ["past_only", "closed_before_taught"], **({"source": q["source"][0], "source_variant": str(q["variants"][int(q["variant"][r["at"][k]])])} if own else {}),
                              **({"legs": legs[k - shown.start]} if pair else {})}
                yield (one["name"], key, "1m", "SEARCH", px, store.at(i), "LONG" if s > 0 else "SHORT", store.at(i), px, NOTIONAL, None, None, store.at(j), px * (1 + s * gross) if one["exit"][0] != "PAIR" else float(m["c"][j]), REASONS[int(q["reason"][r["at"][k]])] if kept else "TIME",
                       NOTIONAL * gross, NOTIONAL * (gross - float(y[k])), NOTIONAL * float(y[k]))
    with Store(STRATEGY, symbol, m, replace=True) as store:
        store.write(rows())
        store.explain(told_.items())
        store.settings(records, configs)


def wishes(directory):
    """For the board (``needs``): what would help the search. Nothing while it has nothing to say."""
    file = folder(directory) / "state.json"
    if not file.exists():
        return
    state, tests = load(directory), tests_of(directory)
    s = summary(state, tests)
    ended = [c for c in state["campaigns"] if c.get("finished")]
    if ended and s["best"] is not None and s["best"] <= (s["luck"] or 0):
        yield "search:luck", "IDEA", "автопоиск", "Ни одно сочетание входа, условий и выхода не сильнее того, что находит случайность. Нужны сведения другого рода, а не новые параметры.", f"сравнено: {s['tried']}, лучшее {s['best']}, случайность {s['luck']}", 95
    if state["few"] > 20:
        yield "search:few", "DATA", "автопоиск", "У части стратегий до 2024 года слишком мало сделок, чтобы искать для них условия.", f"стратегий: {state['few']}", 15
    from scipy.stats import norm
    for x in sorted((x for x in tests if x["check"]["p"] < .05 and not x["confirmed"]), key=lambda x: x["check"]["p"])[:5]:
        c = x["check"]
        yield f"search:near:{x['name']}", "WAIT", "автопоиск", f"{x['name']} близка к порогу. Если преимущество настоящее, для вывода нужно примерно {c['trades'] * (norm.isf(x['needed_p']) / c['t']) ** 2:.0f} новых сделок.", f"вероятность случайности: {c['p']:.2%}", 12


def step(directory, minutes=25):
    """From the service: a process of its own, so that its memory is freed. True when it did something."""
    import subprocess
    if not due(directory):
        return False
    try:
        subprocess.run([sys.executable, "-m", "strategy_audit.auto_search", "run", str(directory), str(minutes)], check=True, timeout=3 * 3600,
                       stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
    except (subprocess.SubprocessError, OSError) as exc:
        from . import needs
        state = load(directory)
        state["failed"] = time.time()
        put(folder(directory) / "state.json", state)
        told = exc.stderr if isinstance(getattr(exc, "stderr", None), str) else ""
        print(told, file=sys.stderr, flush=True)                                     # the whole of it for the log of the service, its last line for the board
        last = (told.strip().splitlines() or [f"код {getattr(exc, 'returncode', '?')}"])[-1]
        needs.fail(directory, "автопоиск", RuntimeError(f"{type(exc).__name__}: {last[:200]}"))
    return True


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    if len(sys.argv) not in (3, 4) or sys.argv[1] not in ("run", "publish"):
        raise SystemExit(__doc__)
    from .books import low_priority
    low_priority()
    {"run": run, "publish": publish}[sys.argv[1]](*sys.argv[2:])
