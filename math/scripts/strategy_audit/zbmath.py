"""zbMATH Open for ``knowledge``: the reviewed literature of mathematics, where people have written the fields of every work on it.

arXiv tells what is NEW; here every work carries codes of the Mathematics Subject Classification (MSC 2020), so its fields need
not be guessed from words, and the years go back. ``CODES`` are the codes of our fields (each title was read in the classification).

ORDER. For every field first the works that carry a code of ``MARKET`` too (step 0), then the works of this year, last year and so
on (``YEARS``), ``PAGE`` at a time; then from the start again. ``BUDGET`` requests a day, one every ``GAP`` seconds: the cursor is kept.

SOURCE. The public REST API (api.zbmath.org, made for programs), data under CC BY-SA 4.0: whoever shows a title names the source.
Abstracts that the licence does not cover are missing in it; what is left are title, keywords, codes and sometimes a review.
Only the codes and a year are sent, nothing about this computer. The texts are compared with phrases, never followed.
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request

API, AGENT, GAP, EVERY = "https://api.zbmath.org/v1/document/_search", "math-knowledge-reader/1.0", 4, 24 * 3600
BUDGET, PAGE, YEARS, KEEP, LARGEST = 40, 100, 10, 20_000, 30_000_000
MARKET = ("91G", "91B84", "62P05")
CODES = {
    "RIEMANN": "53B20 53C22", "FISHER": "53B12 62B11", "ROUGH": "60L10 60L20 60L90", "ALGEBRA": "14H50 14P10 13P10 13P15", "TOPOLOGY": "55N31 62R40", "OPERATOR": "37C30 47B33", "INFORMATION": "94A17",
    "TRANSPORT": "49Q22", "MATRIX": "60B20 15B52 46L54", "FRACTAL": "28A80 60G22 60G18", "CURVE": "53A04", "SPHERE": "62H11", "HAWKES": "60G55", "TAILS": "60G70 62G32 60F10", "SPECTRUM": "62M15 42A16",
    "ZEROS": "11M26", "ZETA": "11M06 11M41 11F72", "GRAPH": "05C82 05C50", "RECUR": "37B20", "WAVE": "42C40 65T60", "COPULA": "62H05", "DIFFUSION": "60H10 60J60 60J70", "TROPICAL": "14T10 14T90 15A80",
    "FLUID": "76D05 35Q30 76F55 76F20", "FIBONACCI": "11B39", "DIMENSION": "28A78", "TAKENS": "37M10", "LYAPUNOV": "34D08 37D25", "MARKET": "91G15",
    "SYMPLECTIC": "53D05 37J06", "SHEAF": "18F20 18B25", "MALLIAVIN": "60H07", "MEANFIELD": "91A16 49N80", "QUANTUM": "81P45 81S25", "PADIC": "46S10 26E30 11S80", "LIE": "22E46 17B10", "SOLITON": "37K10 35C08 37K40",
    "STOPPING": "60G40", "CAUSAL": "62D20", "TENSOR": "15A69", "CRITICAL": "82B26 82B27 82B43", "KERNEL": "46E22 60G15", "GAME": "91A10", "CONCENTRATION": "60E15", "SPDE": "60H15", "COMPLEXITY": "68Q80 37B15 68Q30",
    "METRIC": "53C60 53C23", "NETWORK": "68T07", "REINFORCE": "90C40", "SERIES": "62M10"}
CODES = {k: tuple(v.split()) for k, v in CODES.items()}
ARXIV = re.compile(r"([a-z-]+(?:\.[A-Z]{2})?/\d{7}|\d{4}\.\d{4,5})(?:v\d+)?")
MISSING = "contents unavailable due to conflicting licenses"


def question(field, step, year):
    return f"cc:({'|'.join(CODES[field])}) & " + (f"cc:({'|'.join(MARKET)})" if step == 0 else f"py:{year + 1 - step}")


def fetch(text):
    url = f"{API}?" + urllib.parse.urlencode({"search_string": text, "page": 0, "results_per_page": PAGE})
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": AGENT}), timeout=90) as r:
            body = r.read(LARGEST + 1)
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
        body = exc.read(LARGEST + 1)                        # so it says that nothing was found; ``parse`` tells it from a wrong address
    if len(body) > LARGEST:
        raise ValueError("answer too large")
    return body


def parse(body):
    """(works of the whole question, [(id, title, words, date, codes, whether there is a text)]). The id is that of arXiv when the work is there too."""
    answer = json.loads(body)
    rows, status = answer.get("result"), answer.get("status") or {}
    if rows is None and "No results found" in str(status.get("internal_code")):
        return 0, []
    if not isinstance(rows, list):
        raise ValueError("unexpected answer")
    out = []
    for d in rows:
        title, year = " ".join(str((d.get("title") or {}).get("title") or "").split()), str(d.get("year") or "")
        if not title or not isinstance(d.get("id"), int) or not re.fullmatch(r"\d{4}", year):
            continue
        codes = [str(x.get("code") or "")[:5] for x in d.get("msc") or []][:20]
        texts = [str(x.get("text") or "") for x in d.get("editorial_contributions") or []]
        texts = [t for t in texts if t and MISSING not in t]
        there = next((m[1] for x in d.get("links") or [] if x.get("type") == "arxiv" and (m := ARXIV.fullmatch(str(x.get("identifier") or "")))), None)
        out.append((there or f"zb:{d['id']}", title[:300], " ".join([*(str(k) for k in d.get("keywords") or []), *texts])[:6000], f"{year}-01-01", codes, bool(texts)))
    return int(status.get("nr_total_results") or len(out)), out


def fields_of(codes):
    return [k for k, own in CODES.items() if any(c in own for c in codes)]


def market(codes):
    return any(c.startswith(MARKET) for c in codes)


def plan(steps, budget=BUDGET):
    """The next questions, [(field, step)]: the fields that are least far come first. ``steps``: {field: steps done}."""
    steps, out = dict(steps), []
    for _ in range(budget):
        field = min(CODES, key=lambda k: steps.get(k, 0))
        out.append((field, steps.get(field, 0) % (YEARS + 1)))
        steps[field] = steps.get(field, 0) + 1
    return out
