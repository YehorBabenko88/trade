"""A mathematical engine that invents hypotheses about the price and tests them as simulated strategies.

    python -m strategy_audit.run_hypotheses translate <directory>       (hypotheses/atoms.npz: the adapter)
    python -m strategy_audit.run_hypotheses rounds <directory> [count]  (hypotheses/round-NNNN.json)
    python -m strategy_audit.run_hypotheses publish <directory>         (all rounds -> strategy journal, POSTGRES_DSN)
    python -m strategy_audit.run_hypotheses work <directory>            (all of it, for ever; the service of the stand)

THE HYPOTHESIS. A sentence of ``hypothesis_language`` (fields of mathematics joined by connectors), read every half
hour, says "unusually high" or "unusually low"; then the price goes UP (or DOWN) for 1, 4 or 24 hours. The bounds are
the 2 %, 5 % or 10 % tails of 2020-2023. One position at a time, market orders at the next open, all costs, funding.

THE SEARCH sees results up to the end of 2023 only. Each round tries ``BUDGET`` sentences: new ones, and changes and
crossings of the best known ones, kept in an archive with ONE place per set of fields and horizon, so that unlikely
meetings of fields survive next to the strongest pair. The measure is the t-value of the weekly results after costs less
``.1`` per word or connector; a sentence that lost in either half of the period cannot win. One new sentence in twenty takes a word on which
the learning from all trades leaned (``run_learning.hints``, trades before 2024 only); the measure and the test are the same for all.

THE TEST. The ``FINAL`` best of a round that were never tested and trade differently from each other and from all earlier
ones are looked at ONCE in 2024-2025. A hypothesis is confirmed when its one-sided p there is below
.05 / (round (round + 1)) / FINAL: however long the engine runs, the chance of ever confirming a single false one stays
below 5 %. 2026 is only reported; "profitable" needs a profit there as well. Minutes that did not exist when a round
was made are reported apart ("fresh"): nothing, not even the author of the rules, had seen them.

THE CONTROL. Every round runs a second, equal search with its own archive on the same history with the results of whole weeks
exchanged. What it "finds" is luck; a real round has to do better.

Stops do not take part in any choice. They are reported for the finalists as other settings.
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from zlib import crc32

import numpy as np
from numba import njit

from . import adapter_maker, angles, auto_search, books, data, economy_words, engine, evaluate, footprint_words, hypothesis_language as hl, hypothesis_spaces as hs, knowledge, levels as lv, monte_carlo, needs, news_words, observer, outside, run_neural as rn, run_situations as rs, stats, upkeep
from .seconds import pace

STRATEGY = ("math_hypotheses", "1.0")
SCALES, HOLDS, TAILS, SHAPES = (5, 60, 240), (60, 240, 1440), (.02, .05, .1), ("BOTH", "HIGH", "LOW")
SEARCH_END, CHECK_END = "2024-01-01", evaluate.HOLDOUT
BUDGET, FINAL, LEVEL = 20_000, 10, .05
LEAST_TRADES, LEAST_WEEKS, PRICE_OF_SIZE, ALIKE = 60, 26, .1, .5
WEEK = 7 * data.DAY
STOPS = {"time": (100.0, 0), "sl1": (100.0, .01), "tp1/sl1": (.01, .01), "tp2/sl1": (.02, .01), "tp1/nosl": (.01, 0)}
EVERY_ROUND_SHOWN = 5                # later rounds put only what earned something in the test on the chart
CORRECTED = 1.0                      # how far corrected data may move the t-value of an old test
LEARN_EVERY = 24 * 3600              # seconds between two lessons of ``run_learning``
PAUSE = 4 * 3600                     # seconds between rounds of the service after the first five


def folder(directory):
    out = Path(directory) / "hypotheses"
    out.mkdir(parents=True, exist_ok=True)
    return out


def save(path, write):
    part = path.with_name(f"{path.stem}.{os.getpid()}.part{path.suffix}")
    write(part)
    data.replace(part, path)


# ------------------------------------------------------------------ the adapter

def raw_words(m, book, fill, table=None, step=2000, wait=pace):
    """{word: value before the open of each minute ``fill``} (NaN unknown)."""
    names = hs.outputs()
    needs = np.zeros((len(names), 9), bool)
    for j, (_, _, columns) in enumerate(names):
        needs[j, list(columns)] = True
    out = {}
    for width in SCALES:
        rows = rn.channels(m, book, width)[:, :9]
        got = np.empty((len(fill), len(names)))
        for a in range(0, len(fill), step):
            wait()
            hs.translate(rows, fill[a:a + step], width, needs, hs.COUNT, got[a:a + step], m["c"], m["t"])
        for j, (space, name, _) in enumerate(names):
            out[f"{space}.{name}@{width}"] = got[:, j]
    for name, x in (table or {}).items():
        out[f"TABLE.{name}"] = x
    return out


DEAD = ("TABLE.wall_front", "TABLE.wall_back")                       # "there is a largest order": always true, so it says nothing


def densities(m, rows, book, fill):
    """The largest resting order above (front) and below (back) just before ``fill``: its size over the mean depth of the last hour, and its age."""
    k = np.searchsorted(m["t"], rows["t"].astype("i8") // data.MIN * data.MIN)
    ok = k < len(m["t"])
    ok[ok] &= m["t"][k[ok]] == rows["t"][ok].astype("i8") // data.MIN * data.MIN
    out = {}
    for name, side in (("front", "ask"), ("back", "bid")):
        size, age = np.full((2, len(m["t"])), np.nan)
        size[k[ok]], age[k[ok]] = rows[f"wall_{side}_usd"][ok], rows[f"wall_{side}_age_s"][ok]
        n = book.have60[fill]
        with np.errstate(invalid="ignore", divide="ignore"):
            usual = np.where(n >= 30, book.sum[f"near_{side}_avg", 60][fill] / n, np.nan)
            out[f"TABLE.density_{name}"] = np.where(usual > 0, size[fill - 1] / usual, np.nan)
        out[f"TABLE.density_age_{name}"] = np.where(np.isfinite(usual), age[fill - 1], np.nan)
    return out


def translate(directory):
    m = data.load(directory)
    target = folder(directory) / "atoms.npz"
    last, old = int(m["t"][-1]), None
    if target.exists():
        with np.load(target) as f:
            there = {w.split("@")[0] for w in f["words"].tolist()}
            if int(f["last"]) == last and all(f"{space}.{name}" in there for space, name, _ in hs.outputs()):      # a new space: translate again
                if "TABLE.density_front" in there:
                    return m
                at, old = f["fill"], {w: x for w, x in zip(f["words"].tolist(), f["atoms"]) if w not in DEAD}
        if old:                                                     # the same minutes, only the densities are new
            rows = books.load(directory)
            old.update((w, hl.places(v)) for w, v in densities(m, rows, lv.Book(m, rows), at).items())
            save(target, lambda p: np.savez(p, last=last, fill=at, words=np.array(list(old)), atoms=np.stack(list(old.values()))))
            return m
    began = time.time()
    fill = names = None
    file = Path(directory) / "neural-inputs.npz"
    if file.exists() and file.stat().st_mtime > (Path(directory) / "minutes.npz").stat().st_mtime:
        with np.load(file) as f:
            fill, x, names = f["fill"], f["x"], f["names"].tolist()
    if fill is None:
        known, bars = rn.known_of(m, directory)
        fill, x, names, _ = rn.inputs(m, known, rn.ut.targets(m, bars))
    rows = books.load(directory)
    book = lv.Book(m, rows)
    raw = {w: v for w, v in raw_words(m, book, fill, dict(zip(names, x.T))).items() if w not in DEAD} | densities(m, rows, book, fill)
    atoms = []
    for v in raw.values():
        pace()
        atoms.append(hl.places(v))
    save(target, lambda p: np.savez(p, last=last, fill=fill, words=np.array(list(raw)), atoms=np.stack(atoms)))
    print(len(raw), "words of", len(fill), "moments in", round(time.time() - began), "s", flush=True)
    return m


# ------------------------------------------------------------------ results

class World:
    """Moments, results of a long and a short from each, and the periods."""

    def __init__(self, m, fill, atoms, wait=pace):
        self.m, self.fill, self.wait = m, fill.astype("i8"), wait
        self.t = m["t"][self.fill]
        self.lang = hl.Language(atoms, SCALES)
        n = len(m["t"])
        paid = np.cumsum(np.nan_to_num(m["funding"]) * m["o"])
        cost = engine.COSTS.taker + engine.COSTS.slip_bps / 1e4
        self.net = np.full((2, len(HOLDS), len(fill)), np.nan)      # [long, short]
        self.done = np.empty((len(HOLDS), len(fill)), "i8")
        for h, hold in enumerate(HOLDS):
            j = self.fill + hold - 1
            ok = j < n
            ok[ok] = m["t"][j[ok]] - self.t[ok] == (hold - 1) * data.MIN
            i, j = self.fill[ok], j[ok]
            px, out = m["o"][i], m["c"][j]
            for k, s in enumerate((1, -1)):
                self.net[k, h, ok] = s * (out / px - 1) - cost - cost * out / px - s * (paid[j] - paid[i]) / px
            self.done[h] = self.t + hold * data.MIN
        a, b = evaluate.ms(SEARCH_END), evaluate.ms(CHECK_END)
        gap = evaluate.EMBARGO_MS
        self.week = ((self.t - self.t[0]) // WEEK).astype("i8")
        self.search = int(np.searchsorted(self.t, a - gap - max(HOLDS) * data.MIN))
        self.check = tuple(np.searchsorted(self.t, (a, b - gap - max(HOLDS) * data.MIN)).tolist())
        self.sealed = int(np.searchsorted(self.t, b))

    def mixed(self, seed):
        """The same world with the results of whole weeks of the search period exchanged (none stays)."""
        other = object.__new__(World)
        other.__dict__.update(self.__dict__)
        n = self.search
        order = rn.shuffled(np.arange(n), np.random.default_rng(seed))
        other.net = self.net.copy()
        other.net[:, :, :n] = self.net[:, :, order]
        return other


@njit(cache=True)
def _score(x, low, high, net, week, half, out):
    """``out[hold, shape, way] = (t of the weekly results, trades, weeks with a trade, sum in both halves)`` with one
    position at a time. ``way`` 0: up after high (down after low), 1: the opposite."""
    first = -1
    for k in range(len(x)):
        if np.isfinite(x[k]):
            first = k
            break
    if first < 0:
        return
    events = np.flatnonzero((x >= high) | (x <= low))
    weeks = week[-1] - week[first] + 1
    middle = (week[first] + week[-1] + 1) // 2 if half < 0 else half
    for h in range(net.shape[1]):
        for shape in range(3):
            free, total, square = -1, np.zeros(2), np.zeros(2)
            halves, now = np.zeros((2, 2)), np.zeros(2)
            trades, active, last = 0, 0, -1
            for k in events:
                up = x[k] >= high
                if k < free or (shape == 1 and not up) or (shape == 2 and up) or not np.isfinite(net[0, h, k]):
                    continue
                if week[k] != last:
                    square += now ** 2
                    now[:] = 0
                    last = week[k]
                    active += 1
                for way in range(2):
                    v = net[int(up == (way == 1)), h, k]
                    now[way] += v
                    total[way] += v
                    halves[way, int(week[k] >= middle)] += v
                trades += 1
                free = k + (2, 8, 48)[h]
            square += now ** 2
            for way in range(2):
                spread = square[way] / weeks - (total[way] / weeks) ** 2
                o = out[h, shape, way]
                o[0] = total[way] / weeks / np.sqrt(spread / weeks) if spread > 1e-18 else 0.0
                o[1], o[2], o[3], o[4] = trades, active, halves[way, 0], halves[way, 1]


def bounds(x):
    """Tails of the values of the search period: {tail: (low, high)}; None when the sentence is not alive there."""
    v = np.sort(x[np.isfinite(x)])
    if len(v) < 48 * 120:
        return None
    n = len(v)
    out = {q: (float(v[int(q * n)]), float(v[n - 1 - int(q * n)])) for q in TAILS}
    return out if all(a < b for a, b in out.values()) else None


def judge(world, s):
    """The best way to trade the sentence in the search period, or None."""
    x = world.lang.value(s)[:world.search]
    b = bounds(x)
    if b is None:
        return None
    best = None
    for q, (low, high) in b.items():
        out = np.zeros((len(HOLDS), 3, 2, 5))
        _score(x, low, high, world.net[:, :, :world.search], world.week[:world.search], -1, out)
        good = (out[..., 1] >= LEAST_TRADES) & (out[..., 2] >= LEAST_WEEKS) & (out[..., 3] > 0) & (out[..., 4] > 0)
        t = np.where(good, out[..., 0], -np.inf)
        k = np.unravel_index(np.argmax(t), t.shape)
        if np.isfinite(t[k]) and (best is None or t[k] > best["t"]):
            best = {"t": float(t[k]), "hold": HOLDS[k[0]], "shape": SHAPES[k[1]], "way": 1 - 2 * int(k[2]), "tail": q, "low": low, "high": high, "trades": int(out[k][1])}
    if best:
        best["fitness"] = best["t"] - PRICE_OF_SIZE * hl.size(s)
    return best


def as_told(world, s, how):
    """t in the search period of another sentence traded by the rule of this one; None when it is not alive there."""
    x = world.lang.value(s)[:world.search]
    b = bounds(x)
    if b is None:
        return None
    out = np.zeros((len(HOLDS), 3, 2, 5))
    _score(x, *b[how["tail"]], world.net[:, :, :world.search], world.week[:world.search], -1, out)
    t, n = out[HOLDS.index(how["hold"]), SHAPES.index(how["shape"]), (1 - how["way"]) // 2][:2]
    return float(t) if n >= LEAST_TRADES else None


WAYS = len(HOLDS) * len(SHAPES) * 2 * len(TAILS)


def explore(world, seed, archive, seen, budget=BUDGET, log=None):
    """``budget`` sentences; the archive {(fields, hold): (sentence, how)} is changed in place. Returns how many were alive."""
    rng = np.random.default_rng(seed)
    lang, alive, tried = world.lang, 0, 0
    if not archive:                                                 # the first round begins with every single word
        first = [hl.canonical(w) for w in lang.atoms] + [("GLUE", w) for w in lang.atoms if w.endswith("@5")]
    else:                                                           # later the words of fields it has never met
        met = {f for key in archive for f in key[:-1]}
        first = [hl.canonical(w) for w in lang.atoms if hl.field(w) not in met]
    keys = list(archive)
    while tried < budget:
        if first:
            s = first.pop()
        else:
            if tried % 200 == 0 or not keys:
                keys = list(archive)
            dice = rng.random()

            def parent():
                some = [keys[i] for i in rng.integers(0, len(keys), 3)]
                return archive[max(some, key=lambda k: archive[k][1]["fitness"])][0]
            linked = hl.bridge(rng, lang) if dice < .15 else None     # fields that new papers join
            linked = linked or (hl.hinted(rng, lang) if .15 <= dice < .2 else None)          # words the learning leaned on
            s = linked or hl.invent(rng, lang) if dice < .3 or not keys else hl.change(rng, lang, parent(), parent() if dice > .75 else None)
            s = hl.canonical(s)
        text = hl.write(s)
        if text in seen or not hl.fair(s):
            tried += .02                                            # cannot turn for ever when nothing new is left
            continue
        seen.add(text)
        tried = int(tried) + 1
        world.wait()
        how = judge(world, s)
        if how:
            alive += 1
            key = (*hl.fields(s), how["hold"])
            if key not in archive or how["fitness"] > archive[key][1]["fitness"]:
                archive[key] = (s, how)
        if log and tried % 2000 == 0:
            log(tried, "sentences,", len(archive), "meetings of fields, best t", round(max((v[1]["t"] for v in archive.values()), default=0), 2), flush=True)
    return alive


def taken(world, s, how, lo=0, hi=None):
    """(moments, sides) of the trades, one at a time."""
    x = world.lang.value(s)
    side = np.where(x >= how["high"], 1, np.where(x <= how["low"], -1, 0))
    if how["shape"] != "BOTH":
        side = np.where(side == (1 if how["shape"] == "HIGH" else -1), side, 0)
    h = HOLDS.index(how["hold"])
    k = np.flatnonzero((side != 0) & np.isfinite(world.net[0, h]))
    k = k[(k >= lo) & (k < (len(x) if hi is None else hi))]
    k = k[rs.alone(world.fill[k], world.fill[k] + how["hold"] - 1)]
    return k, side[k] * how["way"]


def held(world, s, how):
    """Side held at each moment of the search period."""
    x = np.zeros(world.search + 48, "i1")
    for k, side in zip(*taken(world, s, how, 0, world.search)):
        x[k:k + how["hold"] // rn.EVERY] = side
    return x


def alike(x, y):
    """Overlap of two hypotheses: moments in the market on the same side, over those of the smaller one."""
    return float((x * y > 0).sum() / max(1, min((x != 0).sum(), (y != 0).sum())))


def finalists(world, archive, earlier, count=FINAL):
    """The best of the archive that nobody has tested and that trade differently."""
    out, known, sides = [], {hl.write(s) for s, _ in earlier}, [held(world, *x) for x in earlier]
    for s, how in sorted(archive.values(), key=lambda v: -v[1]["fitness"]):
        if hl.write(s) in known or how["fitness"] <= 0:
            continue
        world.wait()
        mine = held(world, s, how)
        if all(alike(mine, other) < ALIKE for other in sides):
            out.append((s, how))
            sides.append(mine)
            if len(out) == count:
                break
    return out


# ------------------------------------------------------------------ the test

def weekly_p(world, k, side, how, lo, hi):
    """One-sided p-value that the mean weekly result is not positive (Student), and the t-value."""
    from scipy.stats import t as student
    net = world.net[(side < 0).astype("i8"), HOLDS.index(how["hold"]), k]
    w = world.week[lo:hi]
    if not len(w) or len(k) < 20:
        return 1.0, 0.0
    x = np.bincount(world.week[k] - w[0], net, int(w[-1] - w[0]) + 1)
    if x.std() == 0:
        return 1.0, 0.0
    value = x.mean() / (x.std(ddof=1) / np.sqrt(len(x)))
    return float(student.sf(value, len(x) - 1)), float(value)


def trades(world, market, s, how, setting="time"):
    """Simulated trades over the whole history in the minutes."""
    goal, stop = STOPS[setting]
    x = world.lang.value(s)
    side = np.where(x >= how["high"], 1, np.where(x <= how["low"], -1, 0))
    if how["shape"] != "BOTH":
        side = np.where(side == (1 if how["shape"] == "HIGH" else -1), side, 0)
    k = np.flatnonzero((side != 0) & np.isfinite(world.net[0, HOLDS.index(how["hold"])]))
    i = world.fill[k]
    q = {"fill": i, "side": (side[k] * how["way"]).astype("i8"), "px": world.m["o"][i], "rests": False}
    # A target a hundred times away is none: a short cannot reach a negative price, a long never went there.
    j, why, price = market.exits(q, ((goal, stop, how["hold"]),))
    one = rs.alone(i, j[:, 0])
    q = {a: (b[one] if isinstance(b, np.ndarray) else b) for a, b in q.items()}
    return rn.trades_of(market, q, j[one, 0].astype("i8"), why[one, 0], price[one, 0], k[one])


def usual(world, how, side, lo, hi):
    """Mean result of the same sides at every moment of the period: what the entries themselves add nothing to."""
    x = np.nanmean(world.net[:, HOLDS.index(how["hold"]), lo:hi], axis=1)
    return float((x[0] * (side > 0) + x[1] * (side < 0)).mean()) if len(side) else 0.0


def confirmed_below(number):
    return LEVEL / (number * (number + 1)) / FINAL


def exam_trades(world, market, moments, sides, hold):
    """The exact positions used by the hypothesis exam and its weekly p-value."""
    i = world.fill[moments]
    j = i + hold - 1
    q = {"fill": i, "side": sides, "px": world.m["o"][i], "rests": False}
    return rn.trades_of(market, q, j, np.full(len(i), engine.TIME), world.m["c"][j], moments)


def record(world, market, number, place, s, how, made):
    """Everything known about one finalist."""
    m, tr = world.m, trades(world, market, s, how)
    when = m["t"][tr.entry]
    lo, hi = world.check
    k, side = taken(world, s, how, lo, hi)
    p, t = weekly_p(world, k, side, how, lo, hi)
    exam = evaluate.describe(m, exam_trades(world, market, k, side, how["hold"]))
    b = evaluate.ms(CHECK_END)
    part = lambda ok: evaluate.describe(m, tr.take(ok))                                                    # noqa: E731
    rec = {"strategy": f"HY_{number:03d}_{place:02d}", "formula": hl.write(s), "words": hl.words(s), "fields": [hl.FIELD_WORDS[f] for f in hl.fields(s)], "round": number, "made_ms": made,
           "rule": how, "search": part(when < int(world.t[world.search])), "walk_forward": dict(exam, p=p, t=round(t, 2), needed_p=confirmed_below(number),
                                                                                               usual_bps=round(usual(world, how, side, lo, hi) * 1e4, 2)),
           "holdout": part(when >= b), "fresh": part(when >= made)}
    check, sealed = rec["walk_forward"], rec["holdout"]
    if check["trades"] < 50:
        rec["verdict"] = stats.VERDICTS[2]
    elif p <= confirmed_below(number) and (sealed.get("net_bps") or 0) > 0:
        rec["verdict"] = stats.VERDICTS[0]
    elif (check["net_ci"][1] or 0) < 0:
        rec["verdict"] = stats.VERDICTS[1]
    else:
        rec["verdict"] = stats.VERDICTS[3]
    rec["confirmed"] = p <= confirmed_below(number)
    rows = [rn.settings_row(m, name, trades(world, market, s, how, name), b) for name in STOPS]
    return rec, [r for r in rows if r["trades"]]


# ------------------------------------------------------------------ rounds

def restore(found):
    return hl.read(found["formula"]), found["rule"]


def rounds_done(directory):
    return [json.loads(f.read_text(encoding="utf-8")) for f in sorted(folder(directory).glob("round-????.json"))]


def pack(archive):
    return [[hl.write(s), how] for s, how in archive.values()]


def unpack(rows):
    return {(*hl.fields(hl.read(text)), how["hold"]): (hl.read(text), how) for text, how in rows}


def open_world(directory, wait=pace):
    m = translate(directory)
    with np.load(folder(directory) / "atoms.npz") as f:
        fill, words = f["fill"], dict(zip(f["words"].tolist(), f["atoms"]))
    file = folder(directory) / "archive.json"
    archives = json.loads(file.read_text(encoding="utf-8")).values() if file.exists() else ()
    spoken = [r["formula"] for x in rounds_done(directory) for r in x["records"]] + [text for rows in archives for text, _ in rows]
    words.update(adapter_maker.atoms(directory, m, fill, SCALES, adapter_maker.used_words(spoken)))
    words.update(outside.atoms(directory, m, fill))
    words.update(footprint_words.atoms(directory, m, fill))
    words.update(news_words.atoms(directory, m, fill))
    words.update(economy_words.atoms(directory, m, fill))
    world = World(m, fill, words, wait)
    world.lang.links = knowledge.links(knowledge.load(directory))
    world.lang.hints = hints_of(directory, world.lang.atoms)
    return world


def hints_of(directory, atoms):
    """{word: weight}: what the learning leaned on in trades before 2024, as words of the language, on every window they exist on."""
    file, out = Path(directory) / "audit-learning.json", {}
    if file.exists():
        for name, share in (json.loads(file.read_text(encoding="utf-8")).get("hints") or {}).items():
            for word in ([f"{name}@{w}" for w in SCALES] if "." in name else [f"TABLE.{name}"]):
                if word in atoms:
                    out[word] = share
    return out


def one_round(world, market, before, state, budget=BUDGET, log=print):
    """The next round: search, control, test. ``state``: archives of the search and of the control."""
    number, began = len(before) + 1, time.time()
    earlier = [restore(r) for x in before for r in x["records"]]
    out = {}
    for name, w in (("control", world.mixed(1000 + number)), ("search", world)):
        # The control exchanges other weeks each round: its archive is judged again before it goes on.
        archive = {}
        for s, how in state.get(name, {}).values():
            again = how if name == "search" else judge(w, s)
            if again:
                archive[(*hl.fields(s), again["hold"])] = (s, again)
        seen = {hl.write(s) for s, _ in archive.values()}
        alive = explore(w, number * 2 + (name == "control"), archive, seen, budget, log)
        state[name] = archive
        out[name] = {"tried": budget, "alive": alive, "meetings": len(archive), "best_t": sorted((round(v[1]["t"], 2) for v in archive.values()), reverse=True)[:FINAL]}
    chosen = finalists(world, state["search"], earlier)
    made = max(int(time.time_ns() // 1_000_000), int(world.m["t"][-1]) + data.MIN)
    found = [record(world, market, number, i, s, how, made) for i, (s, how) in enumerate(chosen, 1)]
    # The control's finalists take the same test: with the real results they are sentences chosen by luck.
    luck = []
    for s, how in finalists(world, state["control"], []):
        k, side = taken(world, s, how, *world.check)
        luck.append(round(weekly_p(world, k, side, how, *world.check)[1], 2))
    return {"round": number, "made_ms": made, "selection_timestamp": "wall_clock", "seconds": round(time.time() - began), "ways_per_sentence": WAYS, **out, "control_check_t": luck, "needed_p": confirmed_below(number),
            "records": [r for r, _ in found], "configs": {r["strategy"]: c for r, c in found}}


def line(r):
    a, b, c = r["search"], r["walk_forward"], r["holdout"]
    return (f"{r['strategy']} {a.get('trades')} n{a.get('net_bps')} | check {b.get('trades')} n{b.get('net_bps')} t{b['t']} p{b['p']} (needs {b['needed_p']}) usual {b['usual_bps']}"
            f" | 2026 {c.get('trades')} n{c.get('net_bps')} | {r['verdict']} | {r['formula']}")


def rounds(directory, count=1, world=None):
    world = world or open_world(directory)
    market = rs.Market(world.m)
    home = folder(directory)
    for _ in range(int(count)):
        before = rounds_done(directory)
        file = home / "archive.json"
        state = {k: unpack(v) for k, v in json.loads(file.read_text(encoding="utf-8")).items()} if file.exists() else {}
        new = one_round(world, market, before, state)
        save(file, lambda p: p.write_text(json.dumps({k: pack(v) for k, v in state.items()}), encoding="utf-8"))
        save(home / f"round-{new['round']:04d}.json", lambda p: p.write_text(json.dumps(new, ensure_ascii=False, indent=1), encoding="utf-8"))
        print(f"round {new['round']}: {new['seconds']} s; best t of the search {new['search']['best_t'][:3]}, of the control {new['control']['best_t'][:3]}; control in the test {new['control_check_t']}", flush=True)
        for r in new["records"]:
            print("  ", line(r), flush=True)
    return world


# ------------------------------------------------------------------ journal

def seen_from(world, r):
    """How many views from other fields keep the law of a hypothesis in the search period. Only shown: in the first 100 it did not foretell the test."""
    s, how = restore(r)
    if not hasattr(world, "likeness"):
        world.likeness = angles.Likeness(world)
    seen = angles.views(world, world.likeness, s, how)
    return {"views": len(seen), "views_keep": sum(t >= how["t"] / 2 for _, t in seen)}


def significance_ratio(record):
    exam = record["walk_forward"]
    return exam["p"] / exam["needed_p"]


def map_of(directory, world, done, records, state):
    """What the engine is and has done, for Terminan's page «Матдвижок»: fields, links, rounds, papers."""
    link = {}
    for r in records:
        names = hl.fields(hl.read(r["formula"]))
        for i, a in enumerate(names):
            for b in names[i + 1:]:
                x = link.setdefault((a, b), {"a": a, "b": b, "tested": 0, "papers": 0, "best_t": None})
                x["tested"] += 1
                x["best_t"] = max(r["walk_forward"]["t"], x["best_t"] if x["best_t"] is not None else -99)
    for a, b, n in world.lang.links:
        link.setdefault((a, b), {"a": a, "b": b, "tested": 0, "papers": 0, "best_t": None})["papers"] = n
    count = {}
    for x in state["papers"].values():
        for f in knowledge.fields(x):
            count[f] = count.get(f, 0) + 1
    made, closest = adapter_maker.load(directory), sorted(records, key=significance_ratio)[:12]
    seen = {r["strategy"]: seen_from(world, r) for r in closest}
    speak = [w.split("@")[0] for r in records for w in hl.leaves(hl.read(r["formula"]))]
    tested = [f for r in records for f in hl.fields(hl.read(r["formula"]))]
    newest = sorted(((x["date"], k) for k, x in state["papers"].items() if len(x["fields"]) >= 2 and "src" not in x), reverse=True)
    first = [k for _, k in newest if state["papers"][k]["market"]][:20]
    rest = [k for _, k in newest if k not in first][:20]
    shelf = sorted(((len(knowledge.fields(x)), x["date"], k) for k, x in state["papers"].items() if x.get("src") == "zbmath" and x["market"] and len(knowledge.fields(x)) >= 2), reverse=True)[:25]
    told = sorted(((x["market"], x["date"], k) for k, x in state["papers"].items() if x.get("src") == "repec" and knowledge.fields(x)), reverse=True)[:25]
    reviewed = state.get("zbmath", {})
    return {"strategy": "ENGINE", "verdict": "карта движка", "made_ms": int(time.time() * 1000), "minutes_until": int(world.m["t"][-1]),
            "fields": [{"id": f, "name": hl.FIELD_WORDS[f], "words": len(w), "papers": count.get(f, 0), "tested": tested.count(f), "made": f in knowledge.WANTED_IDS.values()} for f, w in sorted(world.lang.fields.items())],
            "links": sorted(link.values(), key=lambda x: (-x["tested"], -x["papers"]))[:400],
            "rounds": [{"round": x["round"], "tried": x["search"]["tried"], "best_t": x["search"]["best_t"][0], "control_best_t": (x["control"]["best_t"] or [0])[0], "tested": len(x["records"]),
                        "confirmed": sum(r["confirmed"] for r in x["records"]), "best_p": min((r["walk_forward"]["p"] for r in x["records"]), default=None), "needed_p": x["needed_p"]} for x in done],
            "adapters": {"exams": made["exams"], "made": [{"word": a["word"], "field": hl.FIELD_WORDS[a["field"]], "words": hl.OUTPUT_WORDS[a["word"]], "says": a["says"], "made_ms": a["made_ms"],
                                                            "tested": speak.count(a["word"])} for a in reversed(made["adapters"])]},
            "nearest": [{"name": r["strategy"], "words": r["words"], "verdict": r["verdict"], "trades": r["walk_forward"].get("trades"), "net_bps": r["walk_forward"].get("net_bps"), "p": r["walk_forward"]["p"],
                         "needed_p": r["walk_forward"]["needed_p"], "sealed_bps": r["holdout"].get("net_bps"), **seen[r["strategy"]]} for r in closest],
            "needs": needs.listed(needs.collect(directory, world, records, state)), "observer": observer.told(directory),
            "hints": [{"word": hl.words(w), "weight": v} for w, v in sorted(world.lang.hints.items(), key=lambda x: -x[1]) if w.endswith("@60") or w.startswith("TABLE.")][:12],
            "knowledge": {"updated_ms": int(state["updated"] * 1000), "papers": len(state["papers"]), "reviewed": sum(x.get("src") == "zbmath" for x in state["papers"].values()), "economics": sum(x.get("src") == "repec" for x in state["papers"].values()), "reviewed_ms": int(reviewed.get("updated", 0) * 1000), "new": state.get("new", 0), "errors": state["errors"][:3], "wanted": [{**w, "made": sum(a["field"] == knowledge.WANTED_IDS[w["field"]] for a in made["adapters"])} for w in knowledge.wanted(state) if w["field"] in knowledge.WANTED_IDS],
                          "recent": [{"id": k, **{f: state["papers"][k][f] for f in ("title", "date", "market")}, "fields": [hl.FIELD_WORDS[f] for f in state["papers"][k]["fields"]]} for k in first + rest],
                          "shelf": [{"id": k, "title": state["papers"][k]["title"], "date": d, "fields": [hl.FIELD_WORDS[f] for f in knowledge.fields(state["papers"][k])]} for _, d, k in shelf],
                          "reports": [{"id": k, "title": state["papers"][k]["title"], "authors": state["papers"][k]["authors"][:3], "date": d, "fields": [hl.FIELD_WORDS[f] for f in knowledge.fields(state["papers"][k])]} for _, d, k in told]}}


def entries(directory, world, market, all_):
    """Trades and values of EVERY tested formula for ``auto_search``: the journal shows only those that did well in the test years."""
    got = [(k, trades(world, market, s, how)) for k, (_, s, how) in enumerate(all_)]
    t = world.m["t"]
    join = lambda f: np.concatenate([f(k, tr) for k, tr in got])                 # noqa: E731
    save(folder(directory) / "entries.npz", lambda p: np.savez(p, names=np.array([n for n, _, _ in all_]), who=join(lambda k, tr: np.full(len(tr), k)), enter=join(lambda k, tr: t[tr.entry]),
                                                                leave=join(lambda k, tr: t[tr.exit] + data.MIN), side=join(lambda k, tr: tr.side), net=join(lambda k, tr: tr.net), when=world.t,
                                                                values=np.stack([world.lang.value(s) for _, s, _ in all_]).astype("f4")))


def publish(directory, world=None, symbol="BTCUSDT"):
    """Records of all rounds on the newest minutes, trades of those that are shown. Nothing stored is changed."""
    from .publish_research import NOTIONAL, WHY, Store, number
    world = world or open_world(directory)
    m, market = world.m, rs.Market(world.m)
    done = rounds_done(directory)
    total = {"rounds": len(done), "tried": sum(x["search"]["tried"] for x in done), "ways": WAYS, "tested": sum(len(x["records"]) for x in done), "confirmed": sum(r["confirmed"] for x in done for r in x["records"]),
             "false_expected": round(sum(x["needed_p"] * FINAL for x in done), 3)}
    records, configs, kept, state, all_ = [], {}, [], knowledge.load(directory), []
    for x in done:
        made = x["made_ms"]
        if x.get("selection_timestamp") != "wall_clock":
            # Old rounds used the last market minute as a timestamp. The persisted
            # file time is a conservative lower bound for minutes eligible as fresh.
            file = folder(directory) / f"round-{x['round']:04d}.json"
            made = max(made, file.stat().st_mtime_ns // 1_000_000)
        for place, old in enumerate(x["records"], 1):
            s, how = restore(old)
            rec, rows = record(world, market, x["round"], place, s, how, made)
            if not np.isclose(rec["walk_forward"]["t"], old["walk_forward"]["t"], atol=.011):
                if abs(rec["walk_forward"]["t"] - old["walk_forward"]["t"]) > CORRECTED:
                    raise ValueError(f"{rec['strategy']}: the history changed, t {old['walk_forward']['t']} became {rec['walk_forward']['t']}")
                # a gap of the data was closed since: the one look that counts stays as it was, the new number stands beside it
                rec["original_examination"] = {k: old["walk_forward"][k] for k in ("p", "t", "needed_p")} | {"confirmed": old["confirmed"]}
                if not old["confirmed"] and rec["confirmed"]:
                    rec["confirmed"], rec["verdict"] = False, stats.VERDICTS[3]
            rec["engine"] = {**total, "best_t": x["search"]["best_t"][0], "control_best_t": (x["control"]["best_t"] or [0])[0], "control_check_t": x["control_check_t"]}
            rec["papers"] = knowledge.about(state, hl.fields(s))
            records.append(rec)
            configs[rec["strategy"]] = rows
            all_.append((rec["strategy"], s, how))
            if x["round"] <= EVERY_ROUND_SHOWN or (rec["walk_forward"].get("net_bps") or 0) > 0:
                kept.append((rec["strategy"], x["round"] * 100 + place, s, how))
    if not records:
        return
    entries(directory, world, market, all_)
    leaves = lambda s, k: {w: number(world.lang.atoms[w][k], 3) for w in dict.fromkeys(hl.leaves(s))}      # noqa: E731
    with Store(STRATEGY, symbol, m) as store:
        def rows():
            for name, code, s, how in kept:
                tr = trades(world, market, s, how)
                for k in range(len(tr)):
                    i, j, side, px = int(tr.entry[k]), int(tr.exit[k]), int(tr.side[k]), float(m["o"][tr.entry[k]])
                    if m["c"][j] != px * (1 + side * tr.gross[k]) and abs(m["c"][j] / (px * (1 + side * tr.gross[k])) - 1) > 1e-9:
                        raise SystemExit("a trade does not end at the price of its minute")
                    yield (f"{name}_BASE", code * 10_000_000 + int(tr.signal[k]), f"{how['hold'] // 60}h", "MATH", px, store.at(i), "LONG" if side > 0 else "SHORT", store.at(i), px, NOTIONAL, None, None,
                           store.at(j), float(m["c"][j]), WHY[int(tr.reason[k])], NOTIONAL * tr.gross[k], NOTIONAL * (tr.gross[k] - tr.net[k]), NOTIONAL * tr.net[k])

        def reasons():
            for _, code, s, how in kept:
                tr, x = trades(world, market, s, how), world.lang.value(s)
                for k in range(len(tr)):
                    at = int(tr.signal[k])
                    yield code * 10_000_000 + at, {"signal_ms": int(world.t[at]), "side": int(tr.side[k]), "value": number(x[at], 3), "bound": number(how["high"] if x[at] >= how["high"] else how["low"], 3),
                                                   "hours": how["hold"] // 60, "words": hl.words(s), "parts": {hl.words(w): v for w, v in leaves(s, at).items()}, "values": {},
                                                   "checks": ["past_only", "fill_is_next_open", "result_adds_up"]}
        store.write(rows())
        store.explain(reasons())
        store.settings([map_of(directory, world, done, records, state), *records], configs)


def learn_again(directory):
    """Once a day the model of all strategies learns from what the journals have gained; a process of its own, so that its memory is freed."""
    import subprocess
    file = Path(directory) / "audit-learning.json"
    if file.exists() and time.time() - file.stat().st_mtime > LEARN_EVERY:
        subprocess.run([sys.executable, "-m", "strategy_audit.run_learning", "refresh", str(directory)], check=True)


def work(directory):
    """The service: publishes what is not in the journal, makes rounds, sleeps; never ends by itself."""
    from .books import low_priority
    low_priority()
    while True:
        try:
            done = len(rounds_done(directory))
            file = folder(directory) / f"round-{done:04d}.json"
            wait = file.stat().st_mtime + PAUSE - time.time() if done >= EVERY_ROUND_SHOWN else 0
            if wait > 0:
                if upkeep.run(directory):
                    publish(directory)                              # the page shows what the observer saw
                    continue
                if auto_search.step(directory):                     # nothing, unless there are combinations that nobody has tried
                    continue
                if monte_carlo.step(directory):                     # nothing, unless a journal has changed since yesterday
                    continue
                try:
                    outside.trickle(directory, min(wait, 600))      # sleeps when there is nothing left to read
                except Exception as exc:                            # not worth a wish each time: the board tells when it stands still
                    print("outside: liquidations", repr(exc)[:200], file=sys.stderr, flush=True)
                    time.sleep(min(wait, 600))
                continue
            try:
                outside.refresh(directory)
            except Exception as exc:                                # another exchange does not answer: its last days stay unknown
                print("outside: ERROR", repr(exc)[:300], file=sys.stderr, flush=True)
                needs.fail(directory, "данные других бирж", exc)
            knowledge.refresh(directory)
            publish(directory, rounds(directory))
            learn_again(directory)
        except Exception as exc:                                    # a full disk or a restarting database: say so, try again later
            print(datetime.now(timezone.utc).isoformat(timespec="seconds"), "ERROR", repr(exc)[:500], file=sys.stderr, flush=True)
            try:
                needs.fail(directory, "служба гипотез", exc)
            except OSError:
                pass
            time.sleep(600)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    todo = {"translate": translate, "rounds": rounds, "publish": publish, "work": work}
    if len(sys.argv) < 3 or sys.argv[1] not in todo:
        raise SystemExit(__doc__)
    todo[sys.argv[1]](*sys.argv[2:])
