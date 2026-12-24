"""Hypotheses about regions: a small declarative DSL, its validator, the
analysis brief for Claude, the out-of-sample test and local "fantasizing".

A hypothesis is data, never code: a conjunction of at most three clauses over
features from the reviewed composition catalog
(``math_backtest.research.series_composition.METHODS``) or the shape distance
to a selected region, with a threshold, a direction and a horizon::

    {"id": "lag1-revert", "title": "...", "rationale": "...",
     "timeframe": "5m", "window": 32, "direction": "short", "horizon_bars": 4,
     "when": [{"kind": "method", "method": "lag1", "region": null,
               "op": ">", "threshold": 0.8, "threshold_kind": "train_quantile"}]}

The test follows the discipline of ``series_composition``: chronological
train / validation / test parts separated by an embargo, train-only
thresholds, costs, a validation gate, Bonferroni over every hypothesis tested
(including earlier ones the caller reports), and a contiguous block bootstrap
on the test events. The best possible status is ``OOS_RESEARCH_CANDIDATE``;
``qualified``, ``trading_authorized`` and ``execution_authority`` are always
false. Nothing here feeds live or paper trading, readiness or acceptance.
"""
from __future__ import annotations

import json
import math
import re
from math import log, sqrt

from .errors import GeometryError
from .lab import (LABELS, MAX_REGIONS, STEPS, _round, _zpath, digest, distribution, parse_inputs,
                  region_summary, span_indices, usable)

HYPOTHESIS_SCHEMA = "math.geometry.hypothesis.v1"
TEST_SCHEMA = "math.geometry.hypothesis.test.v1"
TEST_RESULT = "math.geometry.hypothesis.test.result.v1"
VALIDATE_SCHEMA = "math.geometry.hypothesis.validate.v1"
VALIDATE_RESULT = "math.geometry.hypothesis.validate.result.v1"
FANTASIZE_SCHEMA = "math.geometry.fantasize.v1"
FANTASIZE_RESULT = "math.geometry.fantasize.result.v1"
BRIEF_SCHEMA = "math.geometry.lab.brief.v1"
BRIEF_RESULT = "math.geometry.lab.brief.result.v1"
MAX_HYPOTHESES = 8
MAX_CLAUSES = 3
MAX_ROWS = 2048
MIN_ROWS = 120
MIN_VALIDATION_EVENTS = 12
MIN_TEST_EVENTS = 24
MAX_PRIOR_TESTS = 100_000
MAX_REGION_SHAPE = 128
FANTASY_LIMIT = 96
FANTASY_TESTED = 3
BOOTSTRAP_RUNS = 256
ID = re.compile(r"^[a-z][a-z0-9_-]{0,39}$")
METHOD_NAME = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
CODE_LIKE = re.compile(
    r"(__|`|\$\(|\$\{|\{\{|<\s*script|=>|\blambda\b|\bimport\b|\beval\s*\(|\bexec\s*\(|\bcompile\s*\("
    r"|\bopen\s*\(|\bos\.|\bsys\.|subprocess|\bdef\s+\w+\s*\(|\bclass\s+\w+|;\s*\w+\s*\(|\bgetattr\b"
    r"|\bglobals\b|\blocals\b|\\x[0-9a-f]{2})", re.IGNORECASE)
OPS = (">", "<")
DIRECTIONS = ("long", "short")
KINDS = ("method", "region_distance")
THRESHOLD_KINDS = ("value", "train_quantile")
HYPOTHESIS_KEYS = ("id", "title", "rationale", "timeframe", "window", "direction", "horizon_bars", "when")
CLAUSE_KEYS = ("kind", "method", "region", "op", "threshold", "threshold_kind")


class Rejected(Exception):
    def __init__(self, code, detail=""):
        super().__init__(code)
        self.code = code
        self.detail = detail


def catalog():
    from math_backtest.research.series_composition import METHODS
    out = []
    for key in sorted(METHODS):
        if key == "shape":  # returns a dict, not a scalar feature
            continue
        out.append({"key": key, "family": METHODS[key].family, "parents": list(METHODS[key].parents),
                    "needs_peer": needs_peer(key)})
    return out


def needs_peer(key):
    from math_backtest.research.series_composition import METHODS
    seen, stack = set(), [key]
    while stack:
        k = stack.pop()
        if k == "peer_returns":
            return True
        if k in seen or k not in METHODS:
            continue
        seen.add(k)
        stack.extend(METHODS[k].parents)
    return False


def method_keys():
    return [m["key"] for m in catalog()]


# -- validation -------------------------------------------------------------------
def _text(value, limit, code):
    if type(value) is not str or len(value) > limit:
        raise Rejected(code, f"string of at most {limit} characters")
    if CODE_LIKE.search(value):
        raise Rejected("CODE_LIKE_STRING", value[:60])
    return value


def validate_hypothesis(raw, region_count, peer_available, timeframes=tuple(STEPS)):
    """A normalised hypothesis, or :class:`Rejected` with a reason code."""
    if type(raw) is not dict:
        raise Rejected("NOT_AN_OBJECT")
    unknown = set(raw) - set(HYPOTHESIS_KEYS) - {"schema"}
    if unknown:
        raise Rejected("UNKNOWN_FIELD", ",".join(sorted(map(str, unknown)))[:80])
    if raw.get("schema", HYPOTHESIS_SCHEMA) != HYPOTHESIS_SCHEMA:
        raise Rejected("SCHEMA")
    for key in HYPOTHESIS_KEYS:
        if key not in raw:
            raise Rejected("MISSING_FIELD", key)
    hid = raw["id"]
    if type(hid) is not str:
        raise Rejected("BAD_TYPE", "id")
    if CODE_LIKE.search(hid):
        raise Rejected("CODE_LIKE_STRING", hid[:60])
    if not ID.match(hid):
        raise Rejected("BAD_ID", hid[:60])
    out = {"schema": HYPOTHESIS_SCHEMA, "id": hid, "title": _text(raw["title"], 120, "BAD_TITLE"),
           "rationale": _text(raw["rationale"], 600, "BAD_RATIONALE")}
    if raw["timeframe"] not in timeframes:
        raise Rejected("UNKNOWN_TIMEFRAME", str(raw["timeframe"])[:20])
    out["timeframe"] = raw["timeframe"]
    if type(raw["window"]) is not int or not 8 <= raw["window"] <= 64:
        raise Rejected("OUT_OF_RANGE", "window 8..64")
    out["window"] = raw["window"]
    if raw["direction"] not in DIRECTIONS:
        raise Rejected("BAD_DIRECTION")
    out["direction"] = raw["direction"]
    if type(raw["horizon_bars"]) is not int or not 1 <= raw["horizon_bars"] <= 64:
        raise Rejected("OUT_OF_RANGE", "horizon_bars 1..64")
    out["horizon_bars"] = raw["horizon_bars"]
    when = raw["when"]
    if type(when) is not list or not 1 <= len(when) <= MAX_CLAUSES:
        raise Rejected("OUT_OF_RANGE", f"when: 1..{MAX_CLAUSES} clauses")
    keys = set(method_keys())
    clauses = []
    for clause in when:
        if type(clause) is not dict:
            raise Rejected("BAD_TYPE", "clause")
        if set(clause) - set(CLAUSE_KEYS):
            raise Rejected("UNKNOWN_FIELD", "clause")
        for key in CLAUSE_KEYS:
            if key not in clause:
                raise Rejected("MISSING_FIELD", "clause." + key)
        kind = clause["kind"]
        if kind not in KINDS:
            raise Rejected("UNKNOWN_FEATURE_KIND", str(kind)[:40])
        c = {"kind": kind, "method": None, "region": None}
        if kind == "method":
            name = clause["method"]
            if type(name) is not str:
                raise Rejected("BAD_TYPE", "method")
            if CODE_LIKE.search(name):
                raise Rejected("CODE_LIKE_STRING", name[:60])
            if not METHOD_NAME.match(name) or name not in keys:
                raise Rejected("UNKNOWN_METHOD", name[:60])
            if needs_peer(name) and not peer_available:
                raise Rejected("METHOD_NEEDS_PEER", name)
            if clause["region"] is not None:
                raise Rejected("BAD_TYPE", "region must be null for kind=method")
            c["method"] = name
        else:
            region = clause["region"]
            if type(region) is not int or not 0 <= region < region_count:
                raise Rejected("UNKNOWN_REGION", str(region)[:20])
            if clause["method"] is not None:
                raise Rejected("BAD_TYPE", "method must be null for kind=region_distance")
            c["region"] = region
        if clause["op"] not in OPS:
            raise Rejected("BAD_OPERATOR", str(clause["op"])[:10])
        c["op"] = clause["op"]
        threshold = clause["threshold"]
        if type(threshold) not in (int, float) or not math.isfinite(threshold) or abs(threshold) > 1e9:
            raise Rejected("BAD_THRESHOLD")
        if clause["threshold_kind"] not in THRESHOLD_KINDS:
            raise Rejected("BAD_THRESHOLD_KIND")
        if clause["threshold_kind"] == "train_quantile" and not 0.0 <= threshold <= 1.0:
            raise Rejected("OUT_OF_RANGE", "train_quantile 0..1")
        c["threshold"] = float(threshold)
        c["threshold_kind"] = clause["threshold_kind"]
        clauses.append(c)
    out["when"] = clauses
    return out


def validate_reply(reply, region_count, peer_available):
    """Validate a Claude reply (or any pasted JSON) against the DSL.

    Returns ``{"accepted": [...], "rejected": [{"index", "id", "reason", "detail"}]}``.
    A reply that is not the expected object is refused as a whole.
    """
    if type(reply) is not dict:
        raise GeometryError("REPLY_NOT_AN_OBJECT")
    if set(reply) - {"summary", "hypotheses", "notes"}:
        raise GeometryError("REPLY_UNKNOWN_FIELD")
    items = reply.get("hypotheses")
    if type(items) is not list:
        raise GeometryError("REPLY_WITHOUT_HYPOTHESES")
    accepted, rejected, ids = [], [], set()
    for index, item in enumerate(items):
        hid = item.get("id") if type(item) is dict and type(item.get("id")) is str else None
        if index >= MAX_HYPOTHESES:
            rejected.append({"index": index, "id": (hid or "")[:40], "reason": "TOO_MANY_HYPOTHESES",
                             "detail": f"at most {MAX_HYPOTHESES}"})
            continue
        try:
            h = validate_hypothesis(item, region_count, peer_available)
            if h["id"] in ids:
                raise Rejected("DUPLICATE_ID", h["id"])
            ids.add(h["id"])
            accepted.append(h)
        except Rejected as exc:
            rejected.append({"index": index, "id": (hid or "")[:40] if hid and not CODE_LIKE.search(hid) else None,
                             "reason": exc.code, "detail": exc.detail[:80]})
    summary = reply.get("summary")
    notes = reply.get("notes")
    clean = lambda s: s[:1200] if type(s) is str and not CODE_LIKE.search(s) else None
    return {"accepted": accepted, "rejected": rejected, "summary": clean(summary), "notes": clean(notes)}


def reply_schema():
    """JSON schema of Claude's reply (structured outputs: no numeric bounds)."""
    clause = {"type": "object", "additionalProperties": False, "required": list(CLAUSE_KEYS),
              "properties": {
                  "kind": {"type": "string", "enum": list(KINDS)},
                  "method": {"type": ["string", "null"], "enum": method_keys() + [None]},
                  "region": {"type": ["integer", "null"]},
                  "op": {"type": "string", "enum": list(OPS)},
                  "threshold": {"type": "number"},
                  "threshold_kind": {"type": "string", "enum": list(THRESHOLD_KINDS)}}}
    hypothesis = {"type": "object", "additionalProperties": False, "required": list(HYPOTHESIS_KEYS),
                  "properties": {
                      "id": {"type": "string"}, "title": {"type": "string"}, "rationale": {"type": "string"},
                      "timeframe": {"type": "string", "enum": list(STEPS)},
                      "window": {"type": "integer"},
                      "direction": {"type": "string", "enum": list(DIRECTIONS)},
                      "horizon_bars": {"type": "integer"},
                      "when": {"type": "array", "items": clause}}}
    return {"type": "object", "additionalProperties": False, "required": ["summary", "hypotheses", "notes"],
            "properties": {"summary": {"type": "string"}, "notes": {"type": "string"},
                           "hypotheses": {"type": "array", "items": hypothesis}}}


def validate_request(request):
    """``POST /math/v1/geometry/hypothesis/validate``."""
    if (type(request) is not dict or request.get("schema") != VALIDATE_SCHEMA
            or not set(request) <= {"schema", "reply", "region_count", "peer_available"}):
        raise GeometryError("INVALID_VALIDATE_REQUEST")
    count = request.get("region_count", 0)
    if type(count) is not int or not 0 <= count <= MAX_REGIONS:
        raise GeometryError("INVALID_VALIDATE_REQUEST", "region_count")
    peer = request.get("peer_available", False)
    if type(peer) is not bool:
        raise GeometryError("INVALID_VALIDATE_REQUEST", "peer_available")
    return {"schema": VALIDATE_RESULT, **LABELS, **validate_reply(request.get("reply"), count, peer)}


# -- brief for Claude ------------------------------------------------------------------
def _compact(value, depth=0, budget=None):
    """Bounded copy of a JSON value: long lists are cut, floats rounded."""
    if depth > 6:
        return "…"
    if type(value) is float:
        return round(value, 5) if math.isfinite(value) else None
    if type(value) is str:
        return value[:200]
    if type(value) is list:
        head = [_compact(v, depth + 1) for v in value[:12]]
        return head + ([f"… {len(value) - 12} more"] if len(value) > 12 else [])
    if type(value) is dict:
        return {str(k)[:60]: _compact(v, depth + 1) for k, v in list(value.items())[:40]}
    return value


def brief(request):
    """``POST /math/v1/geometry/lab/brief``: a compact analysis request (JSON) and
    a Markdown prompt asking for hypotheses in the DSL; plus the reply schema."""
    if (type(request) is not dict or request.get("schema") != BRIEF_SCHEMA
            or not set(request) <= {"schema", "regions", "results", "question", "peer_symbol"}):
        raise GeometryError("INVALID_BRIEF_REQUEST")
    regions, _ = parse_inputs({"regions": request.get("regions", [])})
    if not regions:
        raise GeometryError("INVALID_REGIONS", "at least one region")
    question = request.get("question", "")
    if type(question) is not str or len(question) > 2000:
        raise GeometryError("INVALID_BRIEF_REQUEST", "question: at most 2000 characters")
    results = request.get("results", [])
    if type(results) is not list or len(results) > 16:
        raise GeometryError("INVALID_BRIEF_REQUEST", "results: at most 16")
    peer = request.get("peer_symbol")
    if peer is not None and (type(peer) is not str or not re.match(r"^[A-Z0-9]{2,30}$", peer)):
        raise GeometryError("INVALID_BRIEF_REQUEST", "peer_symbol")
    compact_results = [_compact(r) for r in results]
    body = json.dumps(compact_results, ensure_ascii=False, allow_nan=False)
    if len(body) > 24_000:
        compact_results = [{"op": (r.get("op") if type(r) is dict else None), "truncated": True}
                           for r in results]
    cat = catalog()
    analysis = {"schema": BRIEF_SCHEMA, "regions": [region_summary(r) for r in regions],
                "results": compact_results, "question": question, "peer_symbol": peer,
                "catalog": cat, "limits": {"max_hypotheses": MAX_HYPOTHESES, "max_clauses": MAX_CLAUSES,
                                           "window": [8, 64], "horizon_bars": [1, 64],
                                           "timeframes": list(STEPS)}}
    methods = "\n".join(f"- `{m['key']}` ({m['family']}; parents: {', '.join(m['parents'])}"
                        f"{'; needs a peer series' if m['needs_peer'] else ''})" for m in cat)
    regions_md = "\n".join(
        f"- region {i}: {r['symbol']} {r['timeframe']}, mode `{r['source_mode']}`, "
        f"{len(r['open_times'])} bars from {r['start_ms']} to {r['last_ms']} (UTC ms), "
        f"{len(r['points'])} selected points" for i, r in enumerate(regions))
    prompt = f"""# Research request: hypotheses about selected regions of a market series

You are assisting quantitative *research*. Nothing you propose can place orders;
every hypothesis is tested out of sample by a deterministic engine and is at most
an `OOS_RESEARCH_CANDIDATE`.

## Selected regions (the user selected them in a 3D view of the series geometry)
{regions_md}

## Computed results (as of each region's close; JSON, compacted)
```json
{json.dumps(compact_results, ensure_ascii=False, indent=1)[:24000]}
```

## The user's question
{question or "(none) Which reproducible patterns could explain or extend these regions?"}

## How to answer
Reply with JSON only, matching the provided schema. Propose at most {MAX_HYPOTHESES} hypotheses
(prefer 2–5 distinct ones). Each hypothesis is a conjunction of 1–{MAX_CLAUSES} clauses, a direction
(`long`/`short`), a horizon in bars (1–64), a feature window (8–64 bars) and a timeframe
({", ".join(STEPS)}). A clause is either
- `kind: "method"` with `method` from the catalog below and `region: null`, or
- `kind: "region_distance"` with `region` = a region index above and `method: null`; the feature is
  the RMS distance (0..2) between the z-scored log-price path of the last N bars and the region's path
  (N = region length at that timeframe); small means "looks like the region".
`op` is `>` or `<`. `threshold_kind: "train_quantile"` means the threshold is a quantile 0..1 of
the feature on the training part only (recommended); `"value"` means a raw value.
Identifiers: lowercase `id` (letters, digits, `-`, `_`). No code, formulas or expressions anywhere:
anything that is not this DSL is rejected. Explain the idea briefly in `rationale` and say in `notes`
what would falsify it. The engine applies costs, a chronological train/validation/test split with an
embargo, Bonferroni over every hypothesis tested and a block bootstrap; expect most ideas to fail.

## Method catalog (features of the trailing window; returns in basis points)
{methods}
"""
    return {"schema": BRIEF_RESULT, **LABELS, "request": analysis,
            "request_sha256": digest(analysis), "prompt_markdown": prompt,
            "reply_schema": reply_schema()}


# -- evaluation engine ----------------------------------------------------------------
class Panel:
    """Causal feature rows of one series at one window: row i uses bars
    i-window..i only; targets are read later per horizon."""

    def __init__(self, series, as_of, window, methods, peer=None, region_shapes=None):
        from math_backtest.research.series_composition import _features, _order
        self.step = series["step"]
        n = usable(series, as_of)
        self.t = series["t"][:n]
        self.c = series["c"][:n]
        self.run = [0] * n
        for i in range(1, n):
            self.run[i] = self.run[i - 1] if self.t[i] - self.t[i - 1] == self.step else i
        peer_close = None
        if peer is not None:
            m = usable(peer, as_of)
            peer_close = dict(zip(peer["t"][:m], peer["c"][:m]))
        order = _order(sorted(methods)) if methods else []
        self.rows, self.features = [], {}
        for key in methods:
            self.features[("method", key)] = []
        shapes = region_shapes or {}
        for k in shapes:
            self.features[("region_distance", k)] = []
        first = max(window, n - MAX_ROWS - MAX_REGION_SHAPE)
        for i in range(first, n):
            if self.run[i] > i - window:
                continue
            closes = self.c[i - window:i + 1]
            returns = [(log(b) - log(a)) * 1e4 for a, b in zip(closes, closes[1:])]
            peer_returns = None
            if peer_close is not None:
                times = self.t[i - window:i + 1]
                if all(x in peer_close for x in times):
                    ps = [peer_close[x] for x in times]
                    peer_returns = [(log(b) - log(a)) * 1e4 for a, b in zip(ps, ps[1:])]
            row = {}
            try:
                values = _features(returns, peer_returns, order) if order else {}
            except (ValueError, ArithmeticError):
                continue
            ok = True
            for key in methods:
                v = values.get(key)
                if type(v) not in (int, float) or not math.isfinite(v):
                    ok = False
                    break
                row[("method", key)] = float(v)
            if not ok:
                continue
            for k, shape in shapes.items():
                m = len(shape)
                if i - m + 1 < 0 or self.run[i] > i - m + 1:
                    ok = False
                    break
                z = _zpath(self.c[i - m + 1:i + 1])
                if z is None:
                    ok = False
                    break
                row[("region_distance", k)] = sqrt(sum((u - v) ** 2 for u, v in zip(z, shape)) / m)
            if not ok:
                continue
            self.rows.append(i)
            for key, v in row.items():
                self.features[key].append(v)
        if len(self.rows) > MAX_ROWS:
            cut = len(self.rows) - MAX_ROWS
            self.rows = self.rows[cut:]
            self.features = {k: v[cut:] for k, v in self.features.items()}

    def target(self, i, h):
        if i + h >= len(self.c) or self.run[i + h] > i:
            return None
        return (log(self.c[i + h]) - log(self.c[i])) * 1e4


def _region_shape(series, region, as_of):
    idx = span_indices(series, region["start_ms"], min(as_of, region["as_of_ms"]))
    if len(idx) < 4:
        return None
    idx = idx[-MAX_REGION_SHAPE:]
    return _zpath([series["c"][i] for i in idx]), (series["t"][idx[0]], series["t"][idx[-1]] + series["step"])


def _split(count, embargo):
    n = int(count * 0.6)
    v = int(count * 0.2)
    train = range(0, n)
    validation = range(n + embargo, min(count, n + v))
    test = range(min(count, n + v + embargo), count)
    return train, validation, test


def _events(positions, mask, h):
    """Non-overlapping events: after an event, the next h rows are skipped."""
    out, last = [], None
    for p in positions:
        if mask(p) and (last is None or p - last >= h):
            out.append(p)
            last = p
    return out


def _binomial_tail(wins, n):
    if n == 0:
        return 1.0
    return min(1.0, math.fsum(math.comb(n, k) for k in range(wins, n + 1)) / (2 ** n))


def evaluate(h, panel, cost, trials, excluded=()):
    """Run one validated hypothesis on a panel. ``excluded`` are (start, end)
    time spans (selected regions) no sample may touch."""
    from history_statistics import block_observation_bootstrap
    sign = 1.0 if h["direction"] == "long" else -1.0
    hz = h["horizon_bars"]
    step = panel.step
    positions, targets = [], []
    for p, i in enumerate(panel.rows):
        y = panel.target(i, hz)
        if y is None:
            continue
        lo, hi = panel.t[i] - h["window"] * step, panel.t[i + hz] + step
        if any(not (hi <= a or lo >= b) for a, b in excluded):
            continue
        positions.append(p)
        targets.append(sign * y - cost)
    out = {"id": h["id"], "hypothesis": h, "samples": len(positions), "status": "INSUFFICIENT_DATA",
           "trials": trials, "p_value": 1.0, "corrected_p_value": 1.0, "reasons": []}
    if len(positions) < MIN_ROWS:
        out["reasons"].append(f"fewer than {MIN_ROWS} samples")
        return out
    embargo = hz + h["window"]
    train, validation, test = _split(len(positions), embargo)
    clauses = []
    for c in h["when"]:
        key = (c["kind"], c["method"] if c["kind"] == "method" else c["region"])
        values = panel.features.get(key)
        if values is None:
            out["reasons"].append("feature unavailable")
            return out
        threshold = c["threshold"]
        if c["threshold_kind"] == "train_quantile":
            train_values = sorted(values[positions[k]] for k in train)
            pos = threshold * (len(train_values) - 1)
            a = int(pos)
            b = min(a + 1, len(train_values) - 1)
            threshold = train_values[a] + (train_values[b] - train_values[a]) * (pos - a)
        clauses.append((values, c["op"], threshold))
    out["thresholds"] = [t for _, _, t in clauses]

    def fires(k):
        p = positions[k]
        return all((values[p] > t) if op == ">" else (values[p] < t) for values, op, t in clauses)

    parts = {}
    for name, part in (("training", train), ("validation", validation), ("test", test)):
        ev = _events(part, fires, hz)
        returns = [targets[k] for k in ev]
        wins = sum(1 for r in returns if r > 0)
        parts[name] = {"rows": len(part), "events": len(ev),
                       "start_ms": panel.t[panel.rows[positions[part[0]]]] if len(part) else None,
                       "end_ms": panel.t[panel.rows[positions[part[-1]]]] if len(part) else None,
                       "mean_bps_after_cost": sum(returns) / len(returns) if returns else None,
                       "hit_rate": wins / len(returns) if returns else None, "wins": wins,
                       "returns": returns}
    out.update(training={k: v for k, v in parts["training"].items() if k != "returns"},
               validation={k: v for k, v in parts["validation"].items() if k != "returns"},
               embargo_rows=embargo, cost_bps=cost, selection_basis="VALIDATION_GATE_THEN_TEST",
               p_value_assumption="IID_DIRECTIONAL_SCREEN_ONLY")
    val, tst = parts["validation"], parts["test"]
    out["status"] = "NO_PREDICTIVE_EVIDENCE"
    if val["events"] < MIN_VALIDATION_EVENTS:
        out["reasons"].append(f"validation events < {MIN_VALIDATION_EVENTS}")
    elif not (val["mean_bps_after_cost"] or 0) > 0:
        out["reasons"].append("validation mean after cost <= 0")
    if out["reasons"]:
        out["test"] = None
        return out
    returns = tst["returns"]
    p_value = _binomial_tail(tst["wins"], len(returns))
    corrected = min(1.0, p_value * trials)
    block = max(4, int(sqrt(len(returns)))) if returns else 4
    boot = block_observation_bootstrap(returns, block_size=block, runs=BOOTSTRAP_RUNS) if len(returns) >= 2 else \
        {"samples": len(returns), "ci95": None}
    out["test"] = {k: v for k, v in tst.items() if k != "returns"}
    out["test"]["distribution"] = distribution(returns)
    out.update(p_value=p_value, corrected_p_value=corrected,
               dependence_screen={"method": "CONTIGUOUS_BLOCK_BOOTSTRAP", "runs": BOOTSTRAP_RUNS,
                                  "block": block, "mean_after_cost": boot})
    if len(returns) < MIN_TEST_EVENTS:
        out["reasons"].append(f"test events < {MIN_TEST_EVENTS}")
    if not (tst["mean_bps_after_cost"] or 0) > 0:
        out["reasons"].append("test mean after cost <= 0")
    if corrected > 0.05:
        out["reasons"].append("Bonferroni-corrected p > 0.05")
    if not (boot.get("blocks", 0) >= 4 and boot.get("ci95") and boot["ci95"][0] > 0):
        out["reasons"].append("bootstrap 95% lower bound <= 0")
    if not out["reasons"]:
        out["status"] = "OOS_RESEARCH_CANDIDATE"
    return out


def _context(request, allowed):
    if type(request) is not dict or not set(request) <= allowed:
        raise GeometryError("INVALID_REQUEST", "unknown field")
    regions, series_list = parse_inputs(request)
    symbol = request.get("symbol")
    if type(symbol) is not str or not re.match(r"^[A-Z0-9]{2,30}$", symbol):
        raise GeometryError("INVALID_REQUEST", "symbol")
    peer_symbol = request.get("peer_symbol")
    if peer_symbol is not None and (type(peer_symbol) is not str or peer_symbol == symbol
                                    or not re.match(r"^[A-Z0-9]{2,30}$", peer_symbol)):
        raise GeometryError("INVALID_REQUEST", "peer_symbol")
    cost = request.get("cost_bps", 1.0)
    if type(cost) not in (int, float) or not math.isfinite(cost) or not 0 <= cost <= 100:
        raise GeometryError("PARAM_OUT_OF_RANGE", "cost_bps 0..100")
    prior = request.get("prior_tests", 0)
    if type(prior) is not int or not 0 <= prior <= MAX_PRIOR_TESTS:
        raise GeometryError("PARAM_OUT_OF_RANGE", f"prior_tests 0..{MAX_PRIOR_TESTS}")
    own = [s for s in series_list if s["symbol"] == symbol]
    if not own:
        raise GeometryError("NO_SERIES_FOR_SYMBOL", symbol)
    latest = min(s["t"][-1] + s["step"] for s in own)
    as_of = request.get("as_of_ms", latest)
    if type(as_of) is not int or not 0 <= as_of < 2 ** 53:
        raise GeometryError("INVALID_REQUEST", "as_of_ms")
    for r in regions:
        if r["as_of_ms"] > as_of:
            # A hypothesis about a region cannot be tested before the region is known.
            raise GeometryError("REGION_AFTER_AS_OF", r["id"] or "")
    return regions, series_list, symbol, peer_symbol, float(cost), prior, as_of


def _series(series_list, symbol, tf):
    for s in series_list:
        if s["symbol"] == symbol and s["timeframe"] == tf:
            return s
    return None


def _panel(series_list, symbol, peer_symbol, tf, window, methods, regions, region_ids, as_of):
    series = _series(series_list, symbol, tf)
    if series is None:
        raise GeometryError("NO_SERIES_FOR_TIMEFRAME", tf)
    peer = _series(series_list, peer_symbol, tf) if peer_symbol else None
    shapes, spans = {}, []
    for k in region_ids:
        shaped = _region_shape(series, regions[k], as_of)
        if shaped is None or shaped[0] is None:
            continue
        shapes[k] = shaped[0]
        spans.append(shaped[1])
    for r in regions:
        spans.append((r["start_ms"], r["as_of_ms"]))
    return Panel(series, as_of, window, methods, peer, shapes), spans


def _result(schema, as_of, symbol, regions, payload):
    return {"schema": schema, **LABELS, "symbol": symbol, "as_of_ms": as_of,
            "regions": [region_summary(r) for r in regions], **_round(payload),
            "correction": "BONFERRONI_OVER_ALL_TESTED_HYPOTHESES",
            "replication": "NOT_ESTABLISHED",
            "warning": ("Research only. Overlapping windows are dependent; regions were hand-picked, "
                        "so their own spans are excluded from every sample. A candidate is not a "
                        "trading signal.")}


def run_hypothesis_test(request):
    """``POST /math/v1/geometry/hypothesis/test``."""
    if type(request) is not dict or request.get("schema") != TEST_SCHEMA:
        raise GeometryError("INVALID_TEST_REQUEST", "schema")
    regions, series_list, symbol, peer_symbol, cost, prior, as_of = _context(
        request, {"schema", "hypotheses", "regions", "series", "symbol", "peer_symbol", "cost_bps",
                  "prior_tests", "as_of_ms"})
    raw = request.get("hypotheses")
    if type(raw) is not list or not 1 <= len(raw) <= MAX_HYPOTHESES:
        raise GeometryError("INVALID_TEST_REQUEST", f"1..{MAX_HYPOTHESES} hypotheses")
    hyps = []
    for item in raw:
        try:
            hyps.append(validate_hypothesis(item, len(regions), peer_symbol is not None))
        except Rejected as exc:
            raise GeometryError("INVALID_HYPOTHESIS", f"{exc.code} {exc.detail}"[:100]) from None
    if len({h["id"] for h in hyps}) != len(hyps):
        raise GeometryError("INVALID_HYPOTHESIS", "duplicate id")
    trials = len(hyps) + prior
    results = []
    for h in hyps:
        methods = sorted({c["method"] for c in h["when"] if c["kind"] == "method"})
        region_ids = sorted({c["region"] for c in h["when"] if c["kind"] == "region_distance"})
        panel, spans = _panel(series_list, symbol, peer_symbol, h["timeframe"], h["window"], methods,
                              regions, region_ids, as_of)
        results.append(evaluate(h, panel, cost, trials, spans))
    return _result(TEST_RESULT, as_of, symbol, regions,
                   {"results": results, "trial_count": trials, "prior_tests": prior,
                    "trial_count_basis": "HYPOTHESES_IN_REQUEST_PLUS_PRIOR_TESTS",
                    "input_sha256": digest([[s["symbol"], s["timeframe"],
                                             [[t, c] for t, c in zip(s["t"][:usable(s, as_of)], s["c"])]]
                                            for s in series_list])})


def fantasize(request):
    """``POST /math/v1/geometry/fantasize``: enumerate a bounded set of
    compositions of the selected region with catalog methods, rank them on
    validation only and test the best few once on the held-out part."""
    if type(request) is not dict or request.get("schema") != FANTASIZE_SCHEMA:
        raise GeometryError("INVALID_FANTASIZE_REQUEST", "schema")
    regions, series_list, symbol, peer_symbol, cost, prior, as_of = _context(
        request, {"schema", "regions", "series", "symbol", "peer_symbol", "cost_bps", "prior_tests",
                  "as_of_ms", "region", "timeframe", "window", "horizons"})
    tf = request.get("timeframe", "5m")
    if tf not in STEPS:
        raise GeometryError("PARAM_OUT_OF_RANGE", "timeframe")
    window = request.get("window", 32)
    if type(window) is not int or not 8 <= window <= 64:
        raise GeometryError("PARAM_OUT_OF_RANGE", "window 8..64")
    horizons = request.get("horizons", [1, 4])
    if (type(horizons) is not list or not 1 <= len(horizons) <= 3
            or any(type(x) is not int or not 1 <= x <= 64 for x in horizons) or len(set(horizons)) != len(horizons)):
        raise GeometryError("PARAM_OUT_OF_RANGE", "horizons: 1..3 distinct values 1..64")
    region = request.get("region")
    if region is not None and (type(region) is not int or not 0 <= region < len(regions)):
        raise GeometryError("UNKNOWN_REGION")
    methods = [m["key"] for m in catalog() if not m["needs_peer"] or peer_symbol]
    methods = [m for m in methods if m not in ("surface_cycle", "quadratic_surface_z")] + \
              [m for m in methods if m in ("surface_cycle", "quadratic_surface_z")]
    candidates = []

    def add(when, direction, hz, label):
        if len(candidates) >= FANTASY_LIMIT:
            return
        idx = len(candidates)
        candidates.append({"schema": HYPOTHESIS_SCHEMA, "id": f"f{idx:02d}", "title": label[:120],
                           "rationale": "Generated by bounded local enumeration (no Claude).",
                           "timeframe": tf, "window": window, "direction": direction, "horizon_bars": hz,
                           "when": when})

    def clause(kind, key, op, q):
        return {"kind": kind, "method": key if kind == "method" else None,
                "region": key if kind == "region_distance" else None,
                "op": op, "threshold": q, "threshold_kind": "train_quantile"}

    for hz in horizons:
        if region is not None:
            for direction in DIRECTIONS:
                add([clause("region_distance", region, "<", 0.1)], direction, hz,
                    f"looks like region {region} → {direction} {hz} bars")
        for key in methods:
            for op, q in ((">", 0.8), ("<", 0.2)):
                for direction in DIRECTIONS:
                    when = [clause("method", key, op, q)]
                    if region is not None:
                        when.append(clause("region_distance", region, "<", 0.3))
                    add(when, direction, hz, f"{key} {op} q{q} {'& near region ' + str(region) if region is not None else ''}"
                        f" → {direction} {hz} bars")
    trials = len(candidates) + prior
    used_methods = sorted({c["method"] for h in candidates for c in h["when"] if c["kind"] == "method"})
    panel, spans = _panel(series_list, symbol, peer_symbol, tf, window, used_methods, regions,
                          [region] if region is not None else [], as_of)
    if region is not None and ("region_distance", region) not in panel.features:
        candidates = [h for h in candidates if all(c["kind"] == "method" for c in h["when"])]
    ranked = []
    for h in candidates:
        res = evaluate(h, panel, cost, trials, spans)
        val = res.get("validation") or {}
        score = val.get("mean_bps_after_cost")
        ranked.append((score if score is not None and val.get("events", 0) >= MIN_VALIDATION_EVENTS else None,
                       h["id"], h, res))
    eligible = sorted((r for r in ranked if r[0] is not None and r[0] > 0), key=lambda r: (-r[0], r[1]))
    tested = [r[3] for r in eligible[:FANTASY_TESTED]]
    leaderboard = [{"id": hid, "title": h["title"], "validation_mean_bps_after_cost": score,
                    "validation_events": (res.get("validation") or {}).get("events")}
                   for score, hid, h, res in sorted(ranked, key=lambda r: (r[0] is None, -(r[0] or 0), r[1]))[:24]]
    return _result(FANTASIZE_RESULT, as_of, symbol, regions,
                   {"planned_hypotheses": len(candidates), "tested_hypotheses": len(tested),
                    "selection_basis": "VALIDATION_ONLY", "trial_count": trials, "prior_tests": prior,
                    "trial_count_basis": "PLANNED_ENUMERATION_PLUS_PRIOR_TESTS",
                    "leaderboard": leaderboard, "results": tested})
