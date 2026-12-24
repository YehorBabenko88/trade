"""Research lab: operations on regions selected in the 3D view.

A *region* is what the user selected in Terminan's 3D view: a set of 1m (or
coarser) open times, the selected point coordinates and the identity of the
analysis they came from. The operations here map regions onto other methods,
combine them, overlay them and look for similar shapes in history.

Every operation is causal: it is computed as of the close of its region's last
bar (``as_of_ms``); bars that close later are never read, so changing future
data leaves the result unchanged. Inputs are bounded, results deterministic,
and bad input is refused with a typed :class:`GeometryError`.

Everything is labelled RESEARCH (RESEARCH_DIAGNOSTIC): no result feeds live
or paper trading, readiness or acceptance.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from math import log, sqrt

from . import algebraic, embedding, shapes, ssa, topology
from .analysis import build_series
from .errors import GeometryError
from .linalg import solve, symmetric_eigen

COMPOSE_SCHEMA = "math.geometry.compose.v1"
COMPOSE_RESULT = "math.geometry.compose.result.v1"
REGION_SCHEMA = "math.geometry.region.v1"
SERIES_SCHEMA = "math.geometry.lab.series.v1"
LABELS = {"label": "RESEARCH_DIAGNOSTIC", "research_only": True, "decision_use": "FORBIDDEN",
          "execution_authority": False, "trading_authorized": False, "readiness_input": False,
          "qualified": False}
STEPS = {"1m": 60_000, "5m": 300_000, "15m": 900_000, "1h": 3_600_000}
MAX_SERIES = 4
MAX_SERIES_BARS = 4096
MAX_REGIONS = 8
MAX_REGION_TIMES = 2048
MAX_REGION_POINTS = 512
MAX_OPS = 8
MAX_PARAMS_BYTES = 4096
MIN_SPAN_BARS = 8
MAX_QUERY_BARS = 256
MAX_TOP = 32
MAX_HORIZON = 64
OVERLAY_SAMPLES = 64
SYMBOL = re.compile(r"^[A-Z0-9]{2,30}$")
IDENT = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
HEX64 = re.compile(r"^[0-9a-f]{64}$")
MODES = ("trajectory", "volume", "shapes", "derived")
TRANSFER_METHODS = ("stats", "ssa", "embedding", "algebraic", "shapes", "topology", "composition")
OPS = ("transfer", "union", "intersection", "overlay", "similar")


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode()).hexdigest()


def _int(value, lo, hi, code):
    if type(value) is not int or not lo <= value <= hi:
        raise GeometryError(code, f"integer {lo}..{hi} required")
    return value


def _finite(value, code):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise GeometryError(code, "finite number required")
    return float(value)


def _round(value, digits=6):
    if type(value) is float:
        return round(value, digits) if math.isfinite(value) else None
    if type(value) is list:
        return [_round(v, digits) for v in value]
    if type(value) is tuple:
        return [_round(v, digits) for v in value]
    if type(value) is dict:
        return {k: _round(v, digits) for k, v in value.items()}
    return value


# -- inputs -------------------------------------------------------------------
def parse_series(raw):
    """``math.geometry.lab.series.v1``: bars ``[open_time, o, h, l, c, v]`` of one
    symbol/timeframe, strictly increasing, step aligned. Gaps are allowed and
    never interpolated."""
    if (type(raw) is not dict or raw.get("schema") != SERIES_SCHEMA
            or set(raw) != {"schema", "symbol", "timeframe", "bars"}):
        raise GeometryError("INVALID_SERIES", "schema, symbol, timeframe, bars")
    symbol, tf, bars = raw["symbol"], raw["timeframe"], raw["bars"]
    if type(symbol) is not str or not SYMBOL.match(symbol):
        raise GeometryError("INVALID_SERIES", "symbol")
    if tf not in STEPS:
        raise GeometryError("INVALID_SERIES", "timeframe")
    if type(bars) is not list or not 1 <= len(bars) <= MAX_SERIES_BARS:
        raise GeometryError("SERIES_TOO_LARGE" if type(bars) is list and bars else "INVALID_SERIES",
                            f"1..{MAX_SERIES_BARS} bars")
    step = STEPS[tf]
    t, o, h, l, c, v = [], [], [], [], [], []
    last = None
    for bar in bars:
        if type(bar) is not list or len(bar) != 6:
            raise GeometryError("INVALID_SERIES", "bar = [open_time, o, h, l, c, v]")
        ts = bar[0]
        if type(ts) is not int or not 0 <= ts < 2 ** 53 or ts % step:
            raise GeometryError("INVALID_SERIES", "open_time")
        if last is not None and ts <= last:
            raise GeometryError("INVALID_SERIES", "open_time must increase")
        last = ts
        values = [_finite(x, "INVALID_SERIES") for x in bar[1:]]
        if min(values[:4]) <= 0 or values[4] < 0:
            raise GeometryError("INVALID_SERIES", "prices > 0, volume >= 0")
        t.append(ts)
        for out, x in zip((o, h, l, c, v), values):
            out.append(x)
    return {"symbol": symbol, "timeframe": tf, "step": step, "t": t, "o": o, "h": h, "l": l, "c": c, "v": v}


def parse_region(raw):
    """A region selected in the 3D view (``math.geometry.region.v1``)."""
    allowed = {"schema", "id", "source_mode", "symbol", "timeframe", "window_end_ms", "open_times",
               "point_times", "points", "params", "input_sha256", "method", "created_ms", "note",
               "time_span", "price_span", "label"}
    if type(raw) is not dict or raw.get("schema") != REGION_SCHEMA:
        raise GeometryError("INVALID_REGION", "schema")
    if not set(raw) <= allowed:
        raise GeometryError("INVALID_REGION", "unknown field")
    for key in ("source_mode", "symbol", "timeframe", "window_end_ms", "open_times"):
        if key not in raw:
            raise GeometryError("INVALID_REGION", key)
    if raw["source_mode"] not in MODES:
        raise GeometryError("INVALID_REGION", "source_mode")
    if type(raw["symbol"]) is not str or not SYMBOL.match(raw["symbol"]):
        raise GeometryError("INVALID_REGION", "symbol")
    if raw["timeframe"] not in STEPS:
        raise GeometryError("INVALID_REGION", "timeframe")
    step = STEPS[raw["timeframe"]]
    end = raw["window_end_ms"]
    if type(end) is not int or not 0 <= end < 2 ** 53 or end % step:
        raise GeometryError("INVALID_REGION", "window_end_ms")
    times = raw["open_times"]
    if type(times) is not list or not 1 <= len(times) <= MAX_REGION_TIMES:
        raise GeometryError("REGION_TOO_LARGE" if type(times) is list and times else "INVALID_REGION",
                            f"1..{MAX_REGION_TIMES} open_times")
    for a in times:
        if type(a) is not int or a % step or not 0 <= a <= end:
            # A region cannot contain bars after its own window end.
            raise GeometryError("INVALID_REGION", "open_times")
    if any(b <= a for a, b in zip(times, times[1:])):
        raise GeometryError("INVALID_REGION", "open_times must increase")
    points = raw.get("points", [])
    if type(points) is not list or len(points) > MAX_REGION_POINTS:
        raise GeometryError("REGION_TOO_LARGE", f"at most {MAX_REGION_POINTS} points")
    norm = []
    for p in points:
        if type(p) is not list or not 2 <= len(p) <= 3:
            raise GeometryError("INVALID_REGION", "point = [x, y] or [x, y, z]")
        q = [_finite(x, "INVALID_REGION") for x in p]
        norm.append(q + [0.0] * (3 - len(q)))
    point_times = raw.get("point_times")
    if point_times is not None:
        if type(point_times) is not list or len(point_times) != len(norm):
            raise GeometryError("INVALID_REGION", "point_times must match points")
        for a in point_times:
            if type(a) is not int or not 0 <= a <= end:
                raise GeometryError("INVALID_REGION", "point_times")
    for key in ("id", "method", "note", "label"):
        value = raw.get(key)
        if value is not None and (type(value) is not str or len(value) > 200):
            raise GeometryError("INVALID_REGION", key)
    if raw.get("id") is not None and not IDENT.match(raw["id"]):
        raise GeometryError("INVALID_REGION", "id")
    sha = raw.get("input_sha256")
    if sha is not None and (type(sha) is not str or not HEX64.match(sha)):
        raise GeometryError("INVALID_REGION", "input_sha256")
    params = raw.get("params")
    if params is not None:
        if type(params) is not dict:
            raise GeometryError("INVALID_REGION", "params")
        try:
            size = len(json.dumps(params, allow_nan=False))
        except (TypeError, ValueError):
            raise GeometryError("INVALID_REGION", "params") from None
        if size > MAX_PARAMS_BYTES:
            raise GeometryError("REGION_TOO_LARGE", "params")
    return {"id": raw.get("id"), "source_mode": raw["source_mode"], "symbol": raw["symbol"],
            "timeframe": raw["timeframe"], "step": step, "window_end_ms": end,
            "open_times": list(times), "points": norm,
            "point_times": list(point_times) if point_times is not None else None,
            "params": params, "input_sha256": sha,
            # The region is known once its last bar has closed.
            "as_of_ms": end + step, "start_ms": times[0], "last_ms": times[-1]}


def region_summary(region):
    return {"id": region["id"], "source_mode": region["source_mode"], "symbol": region["symbol"],
            "timeframe": region["timeframe"], "window_end_ms": region["window_end_ms"],
            "start_ms": region["start_ms"], "last_ms": region["last_ms"],
            "bars": len(region["open_times"]), "points": len(region["points"]),
            "input_sha256": region["input_sha256"]}


# -- series helpers -------------------------------------------------------------
def usable(series, as_of):
    """Number of leading bars that closed by ``as_of`` (bars are sorted)."""
    lo, hi = 0, len(series["t"])
    step = series["step"]
    while lo < hi:
        mid = (lo + hi) // 2
        if series["t"][mid] + step <= as_of:
            lo = mid + 1
        else:
            hi = mid
    return lo


def span_indices(series, start_ms, as_of):
    """Indices of bars with open_time >= start and close <= as_of."""
    n = usable(series, as_of)
    first = 0
    while first < n and series["t"][first] < start_ms:
        first += 1
    return list(range(first, n))


def used_digest(series, idx):
    return digest([series["symbol"], series["timeframe"],
                   [[series["t"][i], series["c"][i]] for i in idx]])


def _gaps(series, idx):
    step = series["step"]
    return sum(1 for a, b in zip(idx, idx[1:]) if series["t"][b] - series["t"][a] != step)


def _zpath(closes):
    logs = [log(c) for c in closes]
    m = sum(logs) / len(logs)
    sd = sqrt(sum((x - m) ** 2 for x in logs) / len(logs))
    if not sd > 1e-12:
        return None
    return [(x - m) / sd for x in logs]


def _quantile(sorted_values, q):
    if not sorted_values:
        return None
    pos = q * (len(sorted_values) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(sorted_values) - 1)
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (pos - lo)


def distribution(values):
    """Count, mean, median, quantiles and share of positives of a sample."""
    if not values:
        return {"count": 0}
    s = sorted(values)
    n = len(s)
    mean = sum(s) / n
    sd = sqrt(sum((x - mean) ** 2 for x in s) / n)
    return {"count": n, "mean": mean, "sd": sd, "median": _quantile(s, 0.5),
            "p10": _quantile(s, 0.1), "p90": _quantile(s, 0.9), "min": s[0], "max": s[-1],
            "share_positive": sum(1 for x in s if x > 0) / n}


# -- transfer -----------------------------------------------------------------
def _transfer(op, regions, series_list, catalog):
    region = regions[op["region"]]
    series = series_list[op["series"]]
    as_of = region["as_of_ms"]
    idx = span_indices(series, region["start_ms"], as_of)
    out = {"op": "transfer", "method": op["method"], "region": op["region"],
           "symbol": series["symbol"], "timeframe": series["timeframe"], "as_of_ms": as_of,
           "span_start_ms": region["start_ms"], "bars": len(idx), "gaps": _gaps(series, idx),
           "used_sha256": used_digest(series, idx)}
    if len(idx) < MIN_SPAN_BARS:
        return {**out, "status": "INSUFFICIENT_DATA", "detail": f"at least {MIN_SPAN_BARS} bars in span"}
    closes = [series["c"][i] for i in idx]
    method = op["method"]
    if method == "stats":
        r = [(log(b) - log(a)) * 1e4 for a, b in zip(closes, closes[1:])]
        peak, dd = closes[0], 0.0
        for c in closes:
            peak = max(peak, c)
            dd = min(dd, c / peak - 1.0)
        mean = sum(r) / len(r)
        return {**out, "status": "OK", "value": {
            "return_bps": (log(closes[-1]) - log(closes[0])) * 1e4, "mean_return_bps": mean,
            "volatility_bps": sqrt(sum((x - mean) ** 2 for x in r) / len(r)),
            "max_drawdown": dd, "price_low": min(series["l"][i] for i in idx),
            "price_high": max(series["h"][i] for i in idx)}}
    if method == "composition":
        return _transfer_composition(out, op, series, series_list, idx, catalog)
    x, offset = build_series(closes, "log_close")
    if x is None:
        return {**out, "status": "FLAT_WINDOW"}
    max_lag = max(2, min(24, len(x) // 8))
    tau, tau_method, _, _ = embedding.choose_lag(x, max_lag)
    try:
        if method == "ssa":
            L = min(len(x) // 2, ssa.MAX_EMBEDDING)
            res = ssa.analyze(x, L)
            value = {"embedding_window": res["embedding_window"], "rank_gap": res["rank_gap"],
                     "rank_energy": res["rank_energy"], "singular_values": res["singular_values"][:8],
                     "recurrence_holdout_residual_rel": (res["recurrence"] or {}).get("holdout_residual_rel"),
                     "recurrence_insample_residual_rel": (res["recurrence"] or {}).get("insample_residual_rel")}
        elif method == "embedding":
            dim = None
            try:
                fnn, _ = embedding.false_nearest_neighbours(x, tau, 4)
                dim, _ = embedding.choose_dimension(fnn)
            except GeometryError:
                fnn = []
            value = {"tau": tau, "tau_method": tau_method, "fnn_fractions": fnn, "dimension": dim,
                     "points_3d": len(embedding.delay_points(x, tau, 3)[0])}
        elif method == "algebraic":
            pts, _ = embedding.delay_points(x, tau, 2)
            fit = algebraic.fit_implicit(pts, 3)
            value = {"tau": tau, "degree": fit["degree"], "sampson_rms": fit["sampson_rms"],
                     "nullity": fit["nullity"], "numerical_rank": fit["numerical_rank"],
                     "candidates": fit["candidates"]}
        elif method == "shapes":
            sh = shapes.analyze(closes)
            value = {"swings": len(sh["swings"]), "hull_area": sh["hull"]["area"],
                     "circle": sh["circle"], "conic_type": (sh["conic"] or {}).get("type"),
                     "support_r2": (sh["support"] or {}).get("r2"),
                     "resistance_r2": (sh["resistance"] or {}).get("r2")}
        else:  # topology
            pts, _ = embedding.delay_points(x, tau, 3)
            tp = topology.rips(pts)
            value = {k: tp[k] for k in tp if k not in ("h0",)}
    except GeometryError as exc:
        return {**out, "status": exc.code}
    return {**out, "status": "OK", "value": value}


def _transfer_composition(out, op, series, series_list, idx, catalog):
    key = op["composition_method"]
    methods, order_of, features_of = catalog
    peer_returns = None
    times = [series["t"][i] for i in idx]
    if op.get("peer") is not None:
        peer = series_list[op["peer"]]
        lookup = {t: c for t, c in zip(peer["t"][:usable(peer, out["as_of_ms"])], peer["c"])}
        if all(t in lookup for t in times):
            prices = [lookup[t] for t in times]
            peer_returns = [(log(b) - log(a)) * 1e4 for a, b in zip(prices, prices[1:])]
    closes = [series["c"][i] for i in idx]
    returns = [(log(b) - log(a)) * 1e4 for a, b in zip(closes, closes[1:])]
    try:
        values = features_of(returns, peer_returns, order_of([key]))
    except (ValueError, ZeroDivisionError, ArithmeticError):
        return {**out, "status": "NUMERIC_FAILURE", "composition_method": key}
    scalars = {k: v for k, v in values.items() if type(v) in (int, float)}
    return {**out, "status": "OK" if values.get(key) is not None else "NEEDS_PEER",
            "composition_method": key, "value": values.get(key), "parents": scalars,
            "family": methods[key].family, "peer_used": peer_returns is not None}


# -- union / intersection -------------------------------------------------------
def _segments(times, step):
    out = []
    for t in times:
        if out and t - out[-1][1] == step:
            out[-1][1] = t
        else:
            out.append([t, t])
    return out


def _set_op(op, regions):
    chosen = [regions[i] for i in op["regions"]]
    step = min(r["step"] for r in chosen)
    sets = [set(r["open_times"]) for r in chosen]
    joined = sorted(set.union(*sets) if op["op"] == "union" else set.intersection(*sets))
    # Union is known once every region is; intersection as soon as the
    # shared part is (still never after the last region closes).
    as_of = max(r["as_of_ms"] for r in chosen)
    out = {"op": op["op"], "regions": op["regions"], "as_of_ms": as_of, "count": len(joined),
           "symbols": sorted({r["symbol"] for r in chosen}), "status": "OK" if joined else "EMPTY",
           "segments": _segments(joined, step)[:64]}
    if joined:
        tf = next(k for k, v in STEPS.items() if v == step)
        out["region"] = {"schema": REGION_SCHEMA, "source_mode": "derived",
                         "symbol": chosen[0]["symbol"], "timeframe": tf,
                         "window_end_ms": joined[-1] - joined[-1] % step,
                         "open_times": joined[:MAX_REGION_TIMES],
                         "method": f"{op['op']}({','.join(str(i) for i in op['regions'])})"}
    return out


# -- overlay ---------------------------------------------------------------------
def _resample(points, count):
    n = len(points)
    if n == count:
        return [list(p) for p in points]
    out = []
    for k in range(count):
        pos = k * (n - 1) / (count - 1)
        a = int(pos)
        b = min(a + 1, n - 1)
        w = pos - a
        out.append([points[a][d] * (1 - w) + points[b][d] * w for d in range(3)])
    return out


def _centre(points):
    n = len(points)
    return [sum(p[d] for p in points) / n for d in range(3)]


def fit_affine(a, b):
    """Least-squares affine map b ~ a @ M + t; returns (M rows, t, fitted)."""
    rows = [p + [1.0] for p in a]
    gram = [[sum(r[i] * r[j] for r in rows) for j in range(4)] for i in range(4)]
    ridge = 1e-12 * (sum(gram[i][i] for i in range(4)) or 1.0)
    for i in range(4):
        gram[i][i] += ridge
    cols = []
    for d in range(3):
        rhs = [sum(r[i] * q[d] for r, q in zip(rows, b)) for i in range(4)]
        cols.append(solve(gram, rhs))
    matrix = [[cols[d][i] for d in range(3)] for i in range(3)]
    shift = [cols[d][3] for d in range(3)]
    fitted = [[sum(p[i] * matrix[i][d] for i in range(3)) + shift[d] for d in range(3)] for p in a]
    return matrix, shift, fitted


def fit_similarity(a, b):
    """Orthogonal Procrustes with scale (Horn's quaternion method):
    b ~ s * R a + t. Returns (R rows, s, t, fitted)."""
    ca, cb = _centre(a), _centre(b)
    pa = [[p[d] - ca[d] for d in range(3)] for p in a]
    pb = [[p[d] - cb[d] for d in range(3)] for p in b]
    S = [[sum(p[i] * q[j] for p, q in zip(pa, pb)) for j in range(3)] for i in range(3)]
    (xx, xy, xz), (yx, yy, yz), (zx, zy, zz) = S
    N = [[xx + yy + zz, yz - zy, zx - xz, xy - yx],
         [yz - zy, xx - yy - zz, xy + yx, zx + xz],
         [zx - xz, xy + yx, -xx + yy - zz, yz + zy],
         [xy - yx, zx + xz, yz + zy, -xx - yy + zz]]
    _, vectors = symmetric_eigen(N)
    q0, q1, q2, q3 = vectors[-1]
    R = [[q0 * q0 + q1 * q1 - q2 * q2 - q3 * q3, 2 * (q1 * q2 - q0 * q3), 2 * (q1 * q3 + q0 * q2)],
         [2 * (q1 * q2 + q0 * q3), q0 * q0 - q1 * q1 + q2 * q2 - q3 * q3, 2 * (q2 * q3 - q0 * q1)],
         [2 * (q1 * q3 - q0 * q2), 2 * (q2 * q3 + q0 * q1), q0 * q0 - q1 * q1 - q2 * q2 + q3 * q3]]
    rotated = [[sum(R[i][j] * p[j] for j in range(3)) for i in range(3)] for p in pa]
    den = sum(v * v for p in pa for v in p)
    scale = sum(u * v for p, q in zip(rotated, pb) for u, v in zip(p, q)) / den if den > 0 else 1.0
    shift = [cb[i] - scale * sum(R[i][j] * ca[j] for j in range(3)) for i in range(3)]
    fitted = [[scale * sum(R[i][j] * p[j] for j in range(3)) + shift[i] for i in range(3)] for p in a]
    return R, scale, shift, fitted


def _corr(x, y):
    n = len(x)
    if n < 3:
        return None
    mx, my = sum(x) / n, sum(y) / n
    den = sqrt(sum((u - mx) ** 2 for u in x) * sum((v - my) ** 2 for v in y))
    return sum((u - mx) * (v - my) for u, v in zip(x, y)) / den if den > 0 else None


def _overlay(op, regions):
    ra, rb = regions[op["regions"][0]], regions[op["regions"][1]]
    as_of = max(ra["as_of_ms"], rb["as_of_ms"])
    out = {"op": "overlay", "regions": op["regions"], "align": op["align"], "model": op["model"],
           "as_of_ms": as_of}
    if len(ra["points"]) < 4 or len(rb["points"]) < 4:
        return {**out, "status": "TOO_FEW_POINTS"}
    if op["align"] == "time":
        if ra["point_times"] is None or rb["point_times"] is None:
            return {**out, "status": "NO_POINT_TIMES"}
        tb = {}
        for t, p in zip(rb["point_times"], rb["points"]):
            tb.setdefault(t, p)
        pairs = [(p, tb[t]) for t, p in zip(ra["point_times"], ra["points"]) if t in tb]
        seen, a, b = set(), [], []
        for p, q in pairs:
            key = (tuple(p), tuple(q))
            if key not in seen:
                seen.add(key)
                a.append(p)
                b.append(q)
        if len(a) < 4:
            return {**out, "status": "TOO_FEW_COMMON_POINTS", "common": len(a)}
    else:
        count = min(OVERLAY_SAMPLES, len(ra["points"]), len(rb["points"]))
        a, b = _resample(ra["points"], count), _resample(rb["points"], count)
    if op["model"] == "affine":
        matrix, shift, fitted = fit_affine(a, b)
        transform = {"matrix": matrix, "translation": shift}
    else:
        rot, scale, shift, fitted = fit_similarity(a, b)
        transform = {"rotation": rot, "scale": scale, "translation": shift}
    residual = [sqrt(sum((u - v) ** 2 for u, v in zip(p, q))) for p, q in zip(fitted, b)]
    cb = _centre(b)
    spread = sqrt(sum((q[d] - cb[d]) ** 2 for q in b for d in range(3)) / len(b))
    rms = sqrt(sum(r * r for r in residual) / len(residual))
    flat_f = [v for p in fitted for v in p]
    flat_b = [v for q in b for v in q]
    return {**out, "status": "OK", "pairs": len(a), "transform": transform, "rms_error": rms,
            "relative_rms_error": rms / spread if spread > 0 else None,
            "r2": 1 - (rms / spread) ** 2 if spread > 0 else None,
            "correlation": _corr(flat_f, flat_b),
            "axis_correlation": [_corr([p[d] for p in fitted], [q[d] for q in b]) for d in range(3)],
            "residual_curve": residual[:MAX_REGION_POINTS]}


# -- similarity search -------------------------------------------------------------
def similar_windows(series, start_ms, as_of, horizon, top):
    """Earlier windows whose z-normalised log-price path matches the region's.

    The query is the region span at the series timeframe (bars with
    open_time >= start_ms closing by as_of). Candidates end before the region
    starts and their forward outcome (``horizon`` bars later) has closed by
    as_of, so nothing after the region end is read. Windows with gaps are
    skipped; matches are chosen greedily with an exclusion zone of half the
    query length so neighbours of one match are not counted twice.
    """
    step = series["step"]
    idx = span_indices(series, start_ms, as_of)
    m = len(idx)
    out = {"query_bars": m, "horizon_bars": horizon}
    if m < MIN_SPAN_BARS:
        return {**out, "status": "INSUFFICIENT_DATA"}
    if m > MAX_QUERY_BARS:
        idx = idx[-MAX_QUERY_BARS:]
        m = MAX_QUERY_BARS
        out["query_bars"] = m
        out["query_truncated"] = True
    query = _zpath([series["c"][i] for i in idx])
    if query is None:
        return {**out, "status": "FLAT_WINDOW"}
    n = usable(series, as_of)
    t, c = series["t"], series["c"]
    run = [0] * n
    for i in range(1, n):
        run[i] = run[i - 1] if t[i] - t[i - 1] == step else i
    first_query = idx[0]
    candidates = []
    for e in range(m - 1, n - horizon):
        if t[e] >= t[first_query]:
            break
        s = e - m + 1
        if run[e] > s or run[e + horizon] > s:
            continue
        z = _zpath(c[s:e + 1])
        if z is None:
            continue
        dist = sqrt(sum((u - v) ** 2 for u, v in zip(z, query)) / m)
        candidates.append((dist, e, (log(c[e + horizon]) - log(c[e])) * 1e4))
    out["candidates"] = len(candidates)
    if not candidates:
        return {**out, "status": "NO_CANDIDATES"}
    chosen, blocked = [], []
    for dist, e, fwd in sorted(candidates):
        if any(abs(e - b) < max(1, m // 2) for b in blocked):
            continue
        chosen.append((dist, e, fwd))
        blocked.append(e)
        if len(chosen) >= top:
            break
    matches = [{"start_ms": t[e - m + 1], "end_ms": t[e], "distance": d, "forward_return_bps": f,
                "outcome_close_ms": t[e + horizon] + step} for d, e, f in chosen]
    return {**out, "status": "OK", "matches": matches,
            "forward": distribution([f for _, _, f in chosen]),
            "baseline": distribution([f for _, _, f in candidates]),
            "distance_metric": "RMS_OF_ZSCORED_LOG_PRICE_PATHS",
            "dependence": "Matches and baseline windows overlap in time; counts are not independent samples.",
            "used_sha256": used_digest(series, list(range(n)))}


def _similar(op, regions, series_list):
    region = regions[op["region"]]
    series = series_list[op["series"]]
    res = similar_windows(series, region["start_ms"], region["as_of_ms"], op["horizon"], op["top"])
    return {"op": "similar", "region": op["region"], "symbol": series["symbol"],
            "timeframe": series["timeframe"], "as_of_ms": region["as_of_ms"], **res}


# -- request ----------------------------------------------------------------------
def composition_catalog():
    from math_backtest.research.series_composition import METHODS, _features, _order
    return METHODS, _order, _features


def _series_for(region, series_list):
    for k, s in enumerate(series_list):
        if s["symbol"] == region["symbol"] and s["timeframe"] == region["timeframe"]:
            return k
    for k, s in enumerate(series_list):
        if s["symbol"] == region["symbol"]:
            return k
    raise GeometryError("NO_SERIES_FOR_REGION", region["symbol"])


def parse_ops(raw_ops, regions, series_list, catalog):
    if type(raw_ops) is not list or not 1 <= len(raw_ops) <= MAX_OPS:
        raise GeometryError("INVALID_OPS", f"1..{MAX_OPS} operations")
    methods = catalog[0]
    out = []
    nreg, nser = len(regions), len(series_list)
    for raw in raw_ops:
        if type(raw) is not dict or raw.get("op") not in OPS:
            raise GeometryError("UNKNOWN_OP")
        kind = raw["op"]
        keys = {"transfer": {"op", "region", "method", "series", "composition_method", "peer"},
                "union": {"op", "regions"}, "intersection": {"op", "regions"},
                "overlay": {"op", "regions", "align", "model"},
                "similar": {"op", "region", "series", "horizon", "top"}}[kind]
        if not set(raw) <= keys:
            raise GeometryError("INVALID_OP", f"{kind}: unknown field")
        op = {"op": kind}
        if kind in ("transfer", "similar"):
            op["region"] = _int(raw.get("region"), 0, nreg - 1, "UNKNOWN_REGION")
            if raw.get("series") is None:
                op["series"] = _series_for(regions[op["region"]], series_list)
            else:
                op["series"] = _int(raw["series"], 0, nser - 1, "UNKNOWN_SERIES")
        if kind == "transfer":
            if raw.get("method") not in TRANSFER_METHODS:
                raise GeometryError("UNKNOWN_METHOD", "transfer method")
            op["method"] = raw["method"]
            if op["method"] == "composition":
                key = raw.get("composition_method")
                if type(key) is not str or key not in methods or key == "shape":
                    raise GeometryError("UNKNOWN_METHOD", "composition_method")
                op["composition_method"] = key
                if raw.get("peer") is not None:
                    op["peer"] = _int(raw["peer"], 0, nser - 1, "UNKNOWN_SERIES")
            elif "composition_method" in raw or "peer" in raw:
                raise GeometryError("INVALID_OP", "composition_method only with method=composition")
        elif kind in ("union", "intersection", "overlay"):
            chosen = raw.get("regions")
            want = (2, 2) if kind == "overlay" else (2, MAX_REGIONS)
            if type(chosen) is not list or not want[0] <= len(chosen) <= want[1]:
                raise GeometryError("INVALID_OP", f"regions: {want[0]}..{want[1]} indices")
            op["regions"] = [_int(i, 0, nreg - 1, "UNKNOWN_REGION") for i in chosen]
            if kind == "overlay":
                op["align"] = raw.get("align", "shape")
                op["model"] = raw.get("model", "affine")
                if op["align"] not in ("time", "shape") or op["model"] not in ("affine", "similarity"):
                    raise GeometryError("INVALID_OP", "align time|shape, model affine|similarity")
        elif kind == "similar":
            op["horizon"] = _int(raw.get("horizon", 4), 1, MAX_HORIZON, "PARAM_OUT_OF_RANGE")
            op["top"] = _int(raw.get("top", 10), 1, MAX_TOP, "PARAM_OUT_OF_RANGE")
        out.append(op)
    return out


def parse_inputs(request, allowed_extra=()):
    """Shared validation of ``regions`` and ``series`` lists."""
    regions = request.get("regions", [])
    series = request.get("series", [])
    if type(regions) is not list or len(regions) > MAX_REGIONS:
        raise GeometryError("INVALID_REGIONS", f"at most {MAX_REGIONS} regions")
    if type(series) is not list or len(series) > MAX_SERIES:
        raise GeometryError("INVALID_SERIES", f"at most {MAX_SERIES} series")
    parsed_series = [parse_series(s) for s in series]
    keys = [(s["symbol"], s["timeframe"]) for s in parsed_series]
    if len(set(keys)) != len(keys):
        raise GeometryError("DUPLICATE_SERIES")
    return [parse_region(r) for r in regions], parsed_series


def compose(request):
    """``POST /math/v1/geometry/compose``: a typed list of region operations."""
    if type(request) is not dict or request.get("schema") != COMPOSE_SCHEMA:
        raise GeometryError("INVALID_COMPOSE_REQUEST", "schema")
    if not set(request) <= {"schema", "regions", "series", "ops"}:
        raise GeometryError("INVALID_COMPOSE_REQUEST", "unknown field")
    regions, series_list = parse_inputs(request)
    if not regions:
        raise GeometryError("INVALID_REGIONS", "at least one region")
    catalog = composition_catalog()
    ops = parse_ops(request.get("ops"), regions, series_list, catalog)
    results = []
    for op in ops:
        if op["op"] == "transfer":
            results.append(_transfer(op, regions, series_list, catalog))
        elif op["op"] in ("union", "intersection"):
            results.append(_set_op(op, regions))
        elif op["op"] == "overlay":
            results.append(_overlay(op, regions))
        else:
            results.append(_similar(op, regions, series_list))
    return {"schema": COMPOSE_RESULT, **LABELS, "regions": [region_summary(r) for r in regions],
            "results": _round(results), "ops": ops,
            "note": "Research only: as-of each region close, no execution, trading, readiness or acceptance use."}
