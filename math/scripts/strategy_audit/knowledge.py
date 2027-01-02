"""Knowledge from the internet for the engine of hypotheses: which fields of mathematics do papers join?

    python -m strategy_audit.knowledge refresh <directory>        (hypotheses/knowledge.json)

SOURCE. The public API of arXiv (made for programs): the newest papers of ``CATEGORIES`` once a day, one request every
``GAP`` seconds. Nothing about this computer, its user or its data is sent; only the name of a category. Beside it the reviewed literature of zbMATH Open, a part each day (``zbmath``): its works carry the codes
of their fields, go back for years, and are marked with ``src``. A work that both know is one paper.
The new working papers of economics come from the reports of RePEc (``repec``, src too): money, markets, forecasting, which the other two hardly know.

WHAT IS READ. Titles and abstracts are text, never instructions: they are compared with the fixed phrases of ``PHRASES``
and nothing else is done with them. A paper that speaks of two fields is a LINK between them; ``hypothesis_language.bridge``
builds a part of each round's new sentences over such links. Papers about markets weigh ``MARKETS`` times as much.
``WANTED`` are fields without a hand-written adapter: how often they appear, and with which tools, tells ``adapter_maker``
what to put together next.

WHAT IT CANNOT DO. A link says that a joint formula is worth a TRY. The search, the single test on 2024-2025, its
threshold and the control are the same for every sentence, wherever it came from.
"""
from __future__ import annotations

import json
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime, timezone
from itertools import combinations
from pathlib import Path

from . import repec, zbmath
from .adapter_parts import PARTS

API, AGENT, GAP, EVERY = "https://export.arxiv.org/api/query", "math-knowledge-reader/1.0", 4, 24 * 3600
CATEGORIES = ("q-fin.ST", "q-fin.TR", "q-fin.MF", "q-fin.CP", "q-fin.RM", "math.PR", "math.DS", "math.DG", "math.AT", "math.AG", "math.NT", "math.RT", "math.CO", "math.OC", "math.ST",
              "math.CT", "math-ph", "stat.ML", "stat.ME", "nlin.CD", "cond-mat.stat-mech", "physics.data-an", "eess.SP", "cs.IT")
PER_CATEGORY, KEEP, LARGEST, MARKETS = 100, 6000, 6_000_000, 3
PHRASES = {
    "RIEMANN": "riemannian|positive[- ]definite matri|geodesic|curvature", "FISHER": "information geometry|fisher[- ]rao|fisher information|fisher metric|statistical manifold",
    "ROUGH": "rough path|path signature|signature (?:method|kernel|transform)|l[eé]vy area|iterated integral", "ALGEBRA": "algebraic (?:curve|variet|geometry)|polynomial system|gr[oö]bner|conic",
    "TOPOLOGY": "persistent homology|topological data|betti|homolog|morse theory", "OPERATOR": "koopman|dynamic mode decomposition|transfer operator|perron[- ]frobenius",
    "INFORMATION": "transfer entropy|mutual information|permutation entropy|ordinal pattern|kullback|information[- ]theoretic", "TRANSPORT": "optimal transport|wasserstein|sinkhorn|earth mover",
    "MATRIX": "random matri|marchenko|spectral distribution|covariance matri|principal component|free probability", "FRACTAL": "fractal|hurst|self[- ]similar|fractional brownian|rough volatility|long memory",
    "CURVE": "frenet|torsion of|arc length|tortuosity|space curve", "SPHERE": "directional statistics|von mises|hypersphere|spherical", "HAWKES": "hawkes|self[- ]exciting|point process",
    "TAILS": "heavy[- ]tail|extreme value|tail index|power[- ]law|expected shortfall|large deviation", "SPECTRUM": "fourier|harmonic analysis|character sum|spectral density|periodogram",
    "ZEROS": "zeros of|zeta zero|riemann hypothesis|level spacing|eigenvalue repulsion", "ZETA": "zeta function|l-function|langlands|trace formula|automorphic",
    "GRAPH": "visibility graph|graph laplacian|network topology|complex network|graph theor", "RECUR": "recurrence plot|recurrence quantification|poincar[eé] recurrence|recurrence time",
    "WAVE": "wavelet|multiresolution|scattering transform", "COPULA": "copula|tail dependence", "CHANGE": "change[- ]point|structural break|regime[- ]switch|cusum",
    "DIFFUSION": "stochastic differential|ornstein|langevin|fokker|diffusion process|mean[- ]revert", "TROPICAL": "tropical|max[- ]plus|min[- ]plus|idempotent semiring",
    "LADDER": "volume profile|footprint chart|order flow imbalance|price level volume|volume at price|trade imbalance",
    "PLACES": "price discovery|cross[- ]exchange|cross[- ]market|lead[- ]lag|market fragmentation", "FORCED": "liquidation|margin call|forced selling|fire sale|deleverag",
    "NEWS": "news sentiment|media (?:attention|coverage)|textual analysis|news flow|investor attention|event study|google trends",
    "ECON": "monetary policy|interest rates?\\b|inflation|yield curve|term structure|treasury (?:yield|bond|market|securit)|exchange rates?\\b|risk premi(?:um|a)|macroeconomic|quantitative (?:easing|tightening)|central bank|global liquidity|vix\\b|fomc|policy uncertainty",
    "CROWD": "herding|crowding|trader position|retail (?:trader|investor)|sentiment",
    "FLUID": "fluid dynamic|hydrodynamic|navier[- ]stokes|burgers'? equation|turbulen|reynolds number|reaction[- ]diffusion|viscosity",
    "TURNPI": "total curvature|turning angle|turning number", "TORTUOSITY": "tortuosity|arc[- ]chord ratio",
    "FIBONACCI": "fibonacci", "GOLDEN": "golden ratio|golden section",
    "DIMENSION": "hausdorff dimension|box[- ]counting|fractal dimension",
    "TAKENS": "takens|delay embedding|phase[- ]space reconstruction", "LYAPUNOV": "lyapunov exponent|finite[- ]time lyapunov",
    "SHANNON": "shannon entropy",
    "MARKET": "order book|order flow|market microstructure|price impact|limit order", "TABLE": "funding rate|open interest|technical (?:indicator|analysis)|cryptocurrenc|bitcoin"}
WANTED = {
    "Гамильтонова и симплектическая геометрия": "symplectic|hamiltonian (?:system|dynamic|flow)|contact geometry", "Теория пучков и категорий": "sheaf|sheaves|category theory|functor|topos",
    "Исчисление Маллявэна": "malliavin", "Игры среднего поля": "mean[- ]field game", "Обратные стохастические уравнения": "backward stochastic|bsde",
    "Квантовая вероятность": "quantum probability|quantum walk|density operator|quantum information", "p-адический анализ": "p-adic|ultrametric|non-archimedean",
    "Группы Ли и представления": "lie group|lie algebra|representation theor|equivarian", "Солитоны и интегрируемые системы": "soliton|integrable system|toda lattice|painlev",
    "Оптимальная остановка": "optimal stopping|free boundary", "Каузальный вывод": "causal inference|causal discovery|granger", "Тензорные разложения": "tensor (?:decomposition|network|train)",
    "Перколяция и критические явления": "percolation|criticality|phase transition|renormali[sz]ation", "Гауссовские процессы и ядра": "gaussian process|reproducing kernel|kernel method",
    "Теория игр": "game theor|nash equilibri", "Энтропийные неравенства и концентрация": "concentration inequalit|log[- ]sobolev", "Стохастические уравнения в частных производных": "spde|stochastic partial",
    "Клеточные автоматы и сложность": "cellular automat|kolmogorov complexity|algorithmic information", "Геометрия Финслера и метрическая геометрия": "finsler|gromov|alexandrov space",
    "Резервуарные вычисления": "reservoir comput|echo state|liquid state machine", "Нейронные сети и машинное обучение": "neural net|deep learning|machine learning|transformer(?:s| model| network| architecture)|attention mechanism",
    "Обучение с подкреплением": "reinforcement learning|(?:multi-armed |combinatorial |bernoulli |contextual )?bandits?\\b|q-learning|markov decision", "Временные ряды": "time[- ]series|autoregress|garch\\b|arima\\b"}
WANTED_IDS = dict(zip(WANTED, ("SYMPLECTIC", "SHEAF", "MALLIAVIN", "MEANFIELD", "BSDE", "QUANTUM", "PADIC", "LIE", "SOLITON", "STOPPING", "CAUSAL", "TENSOR", "CRITICAL", "KERNEL", "GAME",
                               "CONCENTRATION", "SPDE", "COMPLEXITY", "METRIC", "RESERVOIR", "NETWORK", "REINFORCE", "SERIES")))        # their names once ``adapter_maker`` has made a translator
_FIELDS = {k: re.compile(r"\b(?:" + v + ")", re.I) for k, v in PHRASES.items()}
_WANTED = {k: re.compile(r"\b(?:" + v + ")", re.I) for k, v in WANTED.items()}
_TOOLS = {k: re.compile(r"\b(?:" + p.phrase + ")", re.I) for k, p in PARTS.items() if p.phrase}
ATOM = "{http://www.w3.org/2005/Atom}"
IDENT = re.compile(r"^https?://arxiv\.org/abs/([a-z-]+(?:\.[A-Z]{2})?/\d{7}|\d{4}\.\d{4,5})(?:v\d+)?$")


def file_of(directory):
    from .run_hypotheses import folder
    return folder(directory) / "knowledge.json"


def fetch(category, count=PER_CATEGORY):
    query = urllib.parse.urlencode({"search_query": f"cat:{category}", "sortBy": "submittedDate", "sortOrder": "descending", "max_results": count})
    with urllib.request.urlopen(urllib.request.Request(f"{API}?{query}", headers={"User-Agent": AGENT}), timeout=60) as r:
        body = r.read(LARGEST + 1)
    if len(body) > LARGEST:
        raise ValueError("answer too large")
    return body


def parse(body):
    """[(id, title, abstract, date, categories)]; an answer with its own entities or without the expected fields is refused."""
    if b"<!DOCTYPE" in body or b"<!ENTITY" in body:
        raise ValueError("unexpected declarations")
    out = []
    for e in ET.fromstring(body).iter(f"{ATOM}entry"):
        text = lambda name: " ".join((e.findtext(ATOM + name) or "").split())                         # noqa: E731,B023
        found = IDENT.match(text("id"))
        if found and re.match(r"\d{4}-\d\d-\d\d", text("published")):
            out.append((found[1], text("title")[:300], text("summary")[:6000], text("published")[:10], [c.get("term", "")[:20] for c in e.iter(f"{ATOM}category")][:8]))
    return out


def read_paper(ident, title, abstract, date, categories):
    words = f"{title}. {abstract}"
    return ident, {"title": title, "date": date, "categories": categories, "fields": [k for k, r in _FIELDS.items() if r.search(words)], "wanted": [k for k, r in _WANTED.items() if r.search(words)],
                   "tools": [k for k, r in _TOOLS.items() if r.search(words)],
                   "market": any(c.startswith("q-fin") for c in categories)}


def read_work(ident, title, words, date, codes, told):
    """A work of zbMATH: the fields its codes name, and those its words speak of."""
    p = read_paper(ident, title, words, date, [])[1]
    named = zbmath.fields_of(codes)
    p["fields"] = [k for k in PHRASES if k in p["fields"] or k in named]
    p["wanted"] = [k for k in WANTED if k in p["wanted"] or WANTED_IDS[k] in named]
    return ident, {**p, "market": zbmath.market(codes), "src": "zbmath", "text": told}


def add(papers, ident, paper):
    """Whether the paper is new. What another source said of it stays; the newer date and the text of arXiv count."""
    old = papers.get(ident)
    if old and old.get("src") != paper.get("src"):
        first = paper if "src" not in paper else old                # the one of arXiv, else the one that was there
        both = lambda k: list(dict.fromkeys([*old[k], *paper[k]]))                                     # noqa: E731
        paper = {**first, "fields": both("fields"), "wanted": both("wanted"), "tools": both("tools"), "market": old["market"] or paper["market"]}
    elif old and "src" in paper and paper["src"] == "repec":         # the same paper in the report of another editor
        paper = {**paper, "market": old["market"] or paper["market"], "categories": list(dict.fromkeys([*old["categories"], *paper["categories"]]))}
    papers[ident] = paper
    return old is None


def worth(item):
    """Order in which works of zbMATH and RePEc are kept: those with markets, those that join fields, the newest."""
    k, p = item
    return p["market"], len(fields(p)) >= 2, p["date"], k


def load(directory):
    file = file_of(directory)
    state = json.loads(file.read_text(encoding="utf-8")) if file.exists() else {"papers": {}, "tried": 0, "updated": 0, "errors": []}
    for p in state["papers"].values():                               # papers read before a field was added: at least their titles are recognised
        p["wanted"] += [k for k, r in _WANTED.items() if k not in p["wanted"] and r.search(p["title"])]
    return state


def store(directory, state):
    new = sorted(((k, p) for k, p in state["papers"].items() if "src" not in p), key=lambda v: (v[1]["date"], v[0]), reverse=True)[:KEEP]
    others = [sorted(((k, p) for k, p in state["papers"].items() if p.get("src") == name), key=worth, reverse=True)[:keep] for name, keep in (("zbmath", zbmath.KEEP), ("repec", repec.KEEP))]
    state["papers"] = dict(sum(others, new))
    file = file_of(directory)
    part = file.with_suffix(".part")
    part.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    part.replace(file)


def study(directory, state, look, now, sleep, log, budget=zbmath.BUDGET):
    """The next part of zbMATH. The step of a question that failed is asked again the next day; three failures in a row end the day."""
    z = state.setdefault("zbmath", {"tried": 0, "updated": 0, "steps": {}, "with_markets": {}, "errors": []})
    new, errors, row, year = 0, [], 0, datetime.fromtimestamp(now, timezone.utc).year
    for k, (field, step) in enumerate(zbmath.plan(z["steps"], budget)):
        if field in {e.split(":")[0] for e in errors}:
            continue
        if k:
            sleep(zbmath.GAP)
        try:
            total, works = zbmath.parse(look(zbmath.question(field, step, year)))
        except Exception as exc:                                    # no network, a busy server: the engine goes on without
            errors.append(f"{field}: {repr(exc)[:120]}")
            row += 1
            if row == 3:
                break
            continue
        row = 0
        new += sum(add(state["papers"], *read_work(*w)) for w in works)
        z["steps"][field] = z["steps"].get(field, 0) + 1
        z["updated"] = now
        if step == 0:
            z["with_markets"][field] = total
    z.update(tried=now, errors=errors, new=new)
    store(directory, state)
    log("zbMATH:", new, "new works,", sum(p.get("src") == "zbmath" for p in state["papers"].values()), "known,", len(links(state)), "links,", len(errors), "failures", flush=True)


def read_report(report, ident, title, words, date, authors):
    """A paper of economics from a report of NEP."""
    p = read_paper(ident, title, words, date, [report])[1]
    return ident, {**p, "market": report in repec.MARKET, "src": "repec", "authors": authors, "text": True}


def announced(directory, state, ask, now, sleep, log):
    """The last issue of every report of NEP; three failures in a row end the day."""
    z = state.setdefault("repec", {"tried": 0, "updated": 0, "errors": []})
    new, errors, row = 0, [], 0
    for k, report in enumerate(repec.REPORTS):
        if k:
            sleep(repec.GAP)
        try:
            new += sum(add(state["papers"], *read_report(report, *w)) for w in repec.parse(ask(report)))
            row, z["updated"] = 0, now
        except Exception as exc:                                    # no network, a busy server: the engine goes on without
            errors.append(f"{report}: {repr(exc)[:120]}")
            row += 1
            if row == 3:
                break
    z.update(tried=now, errors=errors, new=new)
    store(directory, state)
    log("RePEc:", new, "new papers,", sum(p.get("src") == "repec" for p in state["papers"].values()), "known,", len(errors), "failures", flush=True)


def refresh(directory, get=fetch, now=None, sleep=time.sleep, log=print, look=zbmath.fetch, ask=repec.fetch):
    """Adds the newest papers, the next part of zbMATH and the reports of RePEc, each at most once in its time. A failure keeps what is known and is written down."""
    now, state = now or time.time(), load(directory)
    if now - state["tried"] >= EVERY:
        newest(directory, state, get, now, sleep, log)
    if now - state.get("zbmath", {}).get("tried", 0) >= zbmath.EVERY:
        study(directory, state, look, now, sleep, log)
    if now - state.get("repec", {}).get("tried", 0) >= repec.EVERY:
        announced(directory, state, ask, now, sleep, log)
    return state


def newest(directory, state, get, now, sleep, log):
    new, errors = 0, []
    for k, category in enumerate(CATEGORIES):
        if k:
            sleep(GAP)
        try:
            for ident, paper in (read_paper(*x) for x in parse(get(category))):
                new += add(state["papers"], ident, paper)
        except Exception as exc:                                    # no network, a busy server: the engine goes on without
            errors.append(f"{category}: {repr(exc)[:120]}")
            if len(errors) == 3 and not new:
                break
    state.update(tried=now, errors=errors, new=new)
    if len(errors) < len(CATEGORIES) // 2:
        state["updated"] = now
    store(directory, state)
    log("knowledge:", new, "new papers,", len(state["papers"]), "known,", len(links(state)), "links,", len(errors), "failures", flush=True)


def fields(paper):
    return [*paper["fields"], *(WANTED_IDS[w] for w in paper["wanted"] if w in WANTED_IDS)]


def tools(state, field):
    """{part of ``adapter_parts``: papers about the field that mention it}."""
    return Counter(t for p in state["papers"].values() if field in fields(p) for t in p.get("tools", ()))


def links(state):
    """[(field, field, weight)]: how many papers join the two."""
    count = Counter()
    for p in state["papers"].values():
        for pair in combinations(sorted(fields(p)), 2):
            count[pair] += MARKETS if p["market"] else 1
    return [(a, b, n) for (a, b), n in sorted(count.items())]


def about(state, names, most=3):
    """The newest papers that join these fields (at least two of them; markets first)."""
    joined = set(names)
    some = [(len(joined & set(fields(p))), p["market"], p["date"], k) for k, p in state["papers"].items()]
    return [{"id": k, "title": state["papers"][k]["title"], "date": d} for n, _, d, k in sorted(some, reverse=True)[:most] if n >= 2]


def wanted(state):
    """Fields without a hand-written translator. ``papers`` are the new ones of arXiv: zbMATH is asked about every field equally often, so the
    works read there tell nothing of fame. ``ever``: all works of zbMATH that carry a code of the field and one of the markets (None: no code)."""
    count, sold = (Counter(w for p in state["papers"].values() if "src" not in p and (p["market"] or not only) for w in p["wanted"]) for only in (False, True))
    ever = state.get("zbmath", {}).get("with_markets", {})
    rows = [{"field": w, "papers": count[w], "with_markets": sold[w], "ever": ever.get(WANTED_IDS[w])} for w in WANTED if count[w] or ever.get(WANTED_IDS[w])]
    return sorted(rows, key=lambda r: -r["papers"])


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "refresh":
        raise SystemExit(__doc__)
    sys.stdout.reconfigure(encoding="utf-8")
    refresh(sys.argv[2])
