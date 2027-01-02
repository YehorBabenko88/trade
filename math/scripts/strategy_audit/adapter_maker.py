"""Makes translators into fields of mathematics the engine of hypotheses does not have yet, by itself.

    python -m strategy_audit.adapter_maker make <directory>        (hypotheses/adapters.json, made-atoms.npz)

WHERE THE WISH COMES FROM. ``knowledge`` counts which fields without a translator new papers speak of, and which of the
known tools (``adapter_parts``) they mention. Fields and parts that are written about more are tried more often.

WHAT IS MADE. A program: a chain of typed parts, at least one of which builds the field's own object. Nothing is ever
written as code or executed as text; an unknown part or two parts that do not fit are refused.

THE EXAM decides which programs become words. It never sees a price that came after a window, nor any result of a trade:
    works      a finite number on all but one in a thousand windows, many different ones, none of them in half of all windows
    steady     a tenth of noise added to the window leaves the order of the windows about the same
    has sense  in artificial markets it tells at least one KNOWN law from pure chance (area under the curve from ``SENSE``
               up). Which laws, and in which direction, becomes its explanation in words
    is new     its order of real windows of 2020-2023 is not that of any word the engine has (rank correlation below ``NEW``)
Of the programs of a field that pass, those least like what is there are taken. All that a pass means is that the number
says something definite about a window. Whether that is worth money only the search and the test can tell, as for all words.

LIMITS. ``TRIES`` exams for a field, up to three times as many while too few have passed. ``FIRST`` words for each new field, then ``MORE`` a day; at most ``CAP``. Beyond it words that no hypothesis and
no sentence of the archive uses make room. A word is never changed; its number is never given to another one.
"""
from __future__ import annotations

import json
import math
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from zlib import crc32

import numpy as np

from . import adapter_parts as ap, books, data, evaluate, hypothesis_language as hl, hypothesis_spaces as hs, knowledge, levels as lv, run_neural as rn
from .seconds import pace

FIRST, MORE, CAP, TRIES = 2, 6, 120, 40
SENSE, NEW, STEADY = .8, .8, .5
REAL, MADE, EVERY = 1500, 240, 24 * 3600


# ------------------------------------------------------------------ artificial markets with a known law

def chance(n, seed):
    """Windows without any law: moves with heavy tails, a delta that goes with them, everything else independent."""
    rng = np.random.default_rng(seed)
    x = rng.standard_normal((n, hs.LENGTH, 9)) * .5
    move = rng.standard_t(5, (n, hs.LENGTH)) * .75
    return finish(x, move, .5 * move + rng.standard_normal(move.shape) * .8)


def finish(x, move, delta):
    x[:, :, hs.MOVE], x[:, :, hs.DELTA] = move, delta * .3
    x[:, :, hs.RANGE] = np.abs(move) * .8 + np.abs(x[:, :, hs.RANGE])
    return x


def law(name, n, seed):
    rng = np.random.default_rng([seed, crc32(name.encode())])
    x = chance(n, rng.integers(1 << 31))
    e, d = x[:, :, hs.MOVE].copy(), rng.standard_normal((n, hs.LENGTH))
    t = np.arange(hs.LENGTH)
    if name == "up":
        e += .45
    elif name == "down":
        e -= .45
    elif name in ("holds", "returns"):
        a = .5 if name == "holds" else -.5
        for i in range(1, hs.LENGTH):
            e[:, i] += a * e[:, i - 1]
    elif name == "circles":
        e = .5 * e + np.sin(2 * np.pi * (t / 24 + rng.random((n, 1))))
    elif name == "storms":
        e *= np.exp(1.1 * np.sign(np.sin(2 * np.pi * (t / 48 + rng.random((n, 1))))))
    elif name == "jumps":
        e = .5 * e + 5 * (rng.random(e.shape) < .03) * np.sign(rng.standard_normal(e.shape))
    elif name == "turn":
        e += .6 * np.where(t < hs.LENGTH // 2, -1, 1)
    elif name == "falls_fast":
        e = np.where(rng.random(e.shape) < .1, -2.7, .3) + .3 * e
    elif name == "quiet_end":
        e *= np.where(t < 72, 1, .25)
    if name == "delta_first":
        d[:, :-1] = .4 * d[:, :-1] + e[:, 1:]
        return finish(x, e, .7 * d)
    if name == "delta_against":
        return finish(x, e, -.5 * e + .8 * d)
    if name == "delta_silent":
        return finish(x, e, .95 * d)
    x = finish(x, e, .5 * e + .8 * d)
    if name == "together":
        x[:, :, [hs.VOLUME, hs.SIZE, hs.BOOK, hs.DEPTH, hs.EATEN, hs.OI]] += .8 * e[:, :, None]
    return x


LAWS = {"up": "ровный рост", "down": "ровное падение", "holds": "движение продолжается", "returns": "движение сразу отыгрывается", "circles": "цена ходит кругами", "storms": "затишья сменяются бурями",
        "jumps": "редкие скачки", "turn": "падение сменилось ростом", "falls_fast": "растёт медленно, падает рывком", "quiet_end": "рынок затих", "delta_first": "дельта опережает цену",
        "delta_against": "дельта идёт против цены", "delta_silent": "дельта не связана с ценой", "together": "все потоки движутся вместе"}


def ranks(x):
    from scipy.stats import rankdata
    return rankdata(x, axis=0)


def above(a, b):
    """Chance that a value of ``a`` is above one of ``b`` (area under the curve)."""
    r = ranks(np.r_[a, b])
    return (r[:len(a)].sum() / len(a) - (len(a) + 1) / 2) / len(b)


def alike(x, others):
    """Greatest rank correlation of ``x`` with a column of ``others`` (NaN: left out)."""
    best, which = 0.0, None
    for name, y in others.items():
        ok = np.isfinite(x) & np.isfinite(y)
        if ok.sum() >= 200:
            a, b = ranks(x[ok]), ranks(y[ok])
            if a.std() > 0 and b.std() > 0:
                r = abs(float(np.corrcoef(a, b)[0, 1]))
                if r > best:
                    best, which = r, name
    return best, which


class Exam:
    """``real``: windows of the market from before the test period; ``known``: {word: its value there}."""

    def __init__(self, real, known, seed=11):
        self.real, self.known = real, dict(known)
        self.noisy = real + np.random.default_rng(seed).standard_normal(real.shape) * .1 * real.std(1, keepdims=True)
        self.chance = chance(2 * MADE, seed)
        self.laws = {k: law(k, MADE, seed) for k in LAWS}

    def ask(self, text):
        """{passed, why, says, new, value}; ``why`` names the first question a program failed."""
        try:
            with np.errstate(all="ignore"):
                x = ap.run(text, self.real)
                quiet = ap.run(text, self.chance)
                if x.shape != (len(self.real),) or np.isfinite(x).mean() < .999 or not np.isfinite(quiet).all():
                    return {"passed": False, "why": "works"}
                _, count = np.unique(np.round(x[np.isfinite(x)], 9), return_counts=True)
                if len(count) < 50 or count.max() > len(x) / 2:
                    return {"passed": False, "why": "works"}
                if alike(x, {"": ap.run(text, self.noisy)})[0] < STEADY:
                    return {"passed": False, "why": "steady"}
                tells = {k: float(above(ap.run(text, w), quiet)) for k, w in self.laws.items()}
        except (ValueError, IndexError, FloatingPointError, np.linalg.LinAlgError):
            return {"passed": False, "why": "works"}
        if not all(np.isfinite(v) for v in tells.values()) or max(abs(v - .5) for v in tells.values()) < SENSE - .5:
            return {"passed": False, "why": "sense"}
        like, which = alike(x, self.known)
        if like >= NEW:
            return {"passed": False, "why": "new", "like": which}
        return {"passed": True, "why": None, "tells": {k: round(v, 3) for k, v in tells.items()}, "like": which, "likeness": round(like, 3), "value": x}


def says(tells, most=2):
    """«выше, когда …; ниже, когда …» from the artificial markets it recognises best."""
    top = sorted(((abs(v - .5), k, v) for k, v in tells.items() if abs(v - .5) >= SENSE - .5), reverse=True)
    out = []
    for word, ok in (("выше", lambda v: v > .5), ("ниже", lambda v: v < .5)):
        some = [LAWS[k] for _, k, v in top if ok(v)][:most]
        if some:
            out.append(f"{word}, когда {' или '.join(some)}")
    return "; ".join(out)


# ------------------------------------------------------------------ what there is

def file_of(directory):
    from .run_hypotheses import folder
    return folder(directory) / "adapters.json"


def load(directory):
    file = file_of(directory)
    return json.loads(file.read_text(encoding="utf-8")) if file.exists() else {"adapters": [], "next": 1, "tried": 0, "asked": [], "exams": {}}


def register(state):
    """Gives the language the words of the made translators."""
    names = {i: name for name, i in knowledge.WANTED_IDS.items()}
    for a in state["adapters"]:
        hl.FIELD_WORDS[a["field"]] = names[a["field"]][0].lower() + names[a["field"]][1:]
        hl.OUTPUT_WORDS[a["word"]] = ap.words(a["program"])


def columns_of(text):
    return ap.parse(text)[0]


class Market:
    """Windows of the market that end just before a minute, on each scale."""

    def __init__(self, directory, m, scales):
        book = lv.Book(m, books.load(directory))
        self.rows = {w: np.nan_to_num(rn.channels(m, book, w)[:, :9]).astype("f4") for w in scales}

    def windows(self, fill, width):
        """(windows, whether each lies inside the history)."""
        at = np.asarray(fill, "i8")[:, None] + (np.arange(hs.LENGTH) - hs.LENGTH + 1) * width
        return self.rows[width][np.maximum(at, 0)].astype("f8"), at[:, 0] >= 0


def values(market, programs, fill, width, step=2000, wait=pace):
    """(programs, moments): their numbers; NaN where one of the streams is mostly missing, as for all other words."""
    out, needs = np.full((len(programs), len(fill)), np.nan), [list(columns_of(text)) for text in programs]
    for a in range(0, len(fill), step):
        wait()
        x, inside = market.windows(fill[a:a + step], width)
        there = (x != 0).mean(1) >= .8
        for k, text in enumerate(programs):
            ok = inside & there[:, needs[k]].all(1)
            if ok.any():
                with np.errstate(all="ignore"):
                    out[k, a:a + step][ok] = ap.run(text, x[ok])
    return out


# ------------------------------------------------------------------ making

def order(state, papers, rng):
    """Fields in the order in which they get their next words: those with fewer than ``FIRST`` first, much written about before others."""
    have = {i: sum(a["field"] == i for a in state["adapters"]) for i in knowledge.WANTED_IDS.values()}
    fame = {knowledge.WANTED_IDS[w["field"]]: w["papers"] + knowledge.MARKETS * w["with_markets"] + math.sqrt(w["ever"] or 0) for w in knowledge.wanted(papers) if w["field"] in knowledge.WANTED_IDS}
    ids = sorted(have, key=lambda i: -fame.get(i, 0))
    short = [(i, FIRST - have[i]) for i in ids if have[i] < FIRST]
    if short:
        return short
    weight = np.sqrt([1 + fame.get(i, 0) for i in ids]) / np.array([have[i] for i in ids])
    return [(ids[k], 1) for k in rng.choice(len(ids), MORE, False, weight / weight.sum())]


def candidates(field, papers, asked, rng, every, count):
    """Programs of a field that were never asked; parts that papers about it mention come up more often; every length of chain has the same chance."""
    mentioned = knowledge.tools(papers, field)
    some = [p for p in every.get(field, []) if p not in asked]
    if not some:
        return []
    size = np.array([p.count("|") for p in some])
    weight = np.array([np.mean([1 + mentioned.get(q, 0) for q in p.split("|")[1:]]) for p in some]) / np.bincount(size)[size]
    return [some[k] for k in rng.choice(len(some), min(count, len(some)), False, weight / weight.sum())]


def make(directory, fill, market, used=(), now=None, log=print):
    """New words, at most once a day. ``used``: words that hypotheses or sentences of the archive speak."""
    now, state = now or time.time(), load(directory)
    if now - state["tried"] < EVERY:
        return state
    began, papers, rng = time.time(), knowledge.load(directory), np.random.default_rng([state["next"], len(state["asked"])])
    every = {}
    for p in ap.every():
        for f in ap.fields_of(p):
            every.setdefault(f, []).append(p)
    # real windows of the search period only, on the middle scale
    until = np.searchsorted(market.t[fill], evaluate.ms("2024-01-01"))
    k = np.sort(rng.choice(until, min(4 * REAL, until), False))
    x, inside = market.windows(fill[k], 60)
    x = x[inside & ((x[:, :, :7] != 0).mean(1) >= .8).all(1)][:REAL]
    if len(x) < 300:
        raise ValueError("too few whole windows for an exam")
    known = np.stack([hs.read(w) for w in x])
    names = [f"{s}.{o}" for s, o, _ in hs.outputs()][:hs.COUNT]
    exam = Exam(x, dict(zip(names, known.T)))
    for a in state["adapters"]:
        exam.known[a["word"]] = ap.run(a["program"], x)
    made, asked = [], set(state["asked"])
    for field, count in order(state, papers, rng):
        passed = []
        for k, text in enumerate(candidates(field, papers, asked, rng, every, 3 * TRIES)):
            if k >= TRIES and len(passed) >= count:
                break
            pace()
            got = exam.ask(text)
            asked.add(text)
            state["exams"][got["why"] or "passed"] = state["exams"].get(got["why"] or "passed", 0) + 1
            if got["passed"]:
                passed.append((got["likeness"], text, got))
        passed.sort(key=lambda v: v[0])
        for _ in range(count):
            while passed:
                _, text, got = passed.pop(0)
                like, which = alike(got["value"], exam.known)            # those taken a moment ago count as well
                if like < NEW:
                    word = f"{field}.a{state['next']}"
                    state["next"] += 1
                    exam.known[word] = got["value"]
                    made.append({"word": word, "field": field, "program": text, "made_ms": int(now * 1000), "tells": got["tells"], "says": says(got["tells"]), "like": which, "likeness": round(like, 3)})
                    break
    room = CAP - len(made)
    if len(state["adapters"]) > room:
        idle = [a for a in state["adapters"] if a["word"] not in used]
        gone = {a["word"] for a in idle[:len(state["adapters"]) - room]}
        state["adapters"] = [a for a in state["adapters"] if a["word"] not in gone]
    state.update(adapters=state["adapters"] + made, asked=sorted(asked), tried=now, seconds=round(time.time() - began))
    part = file_of(directory).with_suffix(".part")
    part.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    part.replace(file_of(directory))
    log("translators:", len(made), "made,", len(state["adapters"]), "in all; exams so far", state["exams"], state["seconds"], "s", flush=True)
    return state


def atoms(directory, m, fill, scales, used=(), log=print):
    """{word@minutes: places} of all made translators; only what is not on disk for these minutes is computed."""
    from .run_hypotheses import folder, save
    target, last, there = folder(directory) / "made-atoms.npz", int(m["t"][-1]), {}
    if target.exists():
        with np.load(target) as f:
            if int(f["last"]) == last and np.array_equal(f["fill"], fill):
                there = dict(zip(f["words"].tolist(), f["atoms"]))
    state = load(directory)
    late = time.time() - state["tried"] >= EVERY
    wanted = lambda s: {f"{a['word']}@{w}": (a["program"], w) for a in s["adapters"] for w in scales}                    # noqa: E731
    if late or any(w not in there for w in wanted(state)):
        market = Market(directory, m, scales)
        market.t = m["t"]
        try:
            state = make(directory, fill, market, used, log=log)
        except Exception as exc:                                    # the engine goes on with the words it has
            log("translators: ERROR", repr(exc)[:300], flush=True)
            from . import needs
            needs.fail(directory, "сборка переводчиков", exc)
        out = {w: there[w] for w in wanted(state) if w in there}
        for width in scales:
            due = {w: text for w, (text, minutes) in wanted(state).items() if minutes == width and w not in out}
            out.update(zip(due, map(hl.places, values(market, list(due.values()), fill, width))))
        if out:
            save(target, lambda p: np.savez(p, last=last, fill=fill, words=np.array(list(out)), atoms=np.stack(list(out.values()))))
        there = out
    register(state)
    return {w: there[w] for w in wanted(state)}


def used_words(texts):
    return {w.split("@")[0] for t in texts for w in hl.leaves(hl.read(t))}


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "make":
        raise SystemExit(__doc__)
    sys.stdout.reconfigure(encoding="utf-8")
    from .run_hypotheses import open_world
    world = open_world(sys.argv[2])
    for a in load(sys.argv[2])["adapters"]:
        print(a["word"], datetime.fromtimestamp(a["made_ms"] / 1000, timezone.utc).date(), hl.OUTPUT_WORDS[a["word"]], "|", a["says"], "| ближе всего", a["like"], a["likeness"])
