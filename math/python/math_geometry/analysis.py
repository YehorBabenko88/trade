"""Geometric analysis of one causal window of a market-history document.

``prepare`` validates a ``math.backtest.market-history.v1`` document with
Math's own loader. ``window_input`` cuts the closed 1m candles with
``end_ms - (window-1) min <= open_time <= end_ms``; nothing after
``end_ms`` is read, so a result for window end t depends only on data <= t.
``analyze_window`` maps that window onto geometric objects.

Every result is labelled RESEARCH_DIAGNOSTIC: it carries no execution or
trading authority and must not feed trading, simulation, readiness or
acceptance decisions.
"""
from __future__ import annotations

import hashlib
import json
import time
from math import ceil, log, sqrt

from . import algebraic, embedding, shapes, ssa, topology
from .errors import GeometryError

REQUEST_SCHEMA = "math.geometry.analyze.v1"
RESULT_SCHEMA = "math.geometry.result.v1"
MINUTE_MS = 60_000
MAX_HISTORY_ROWS = 2880
MIN_POINTS = 48
MAX_MISSING_SHARE = 0.2
LABELS = {"label": "RESEARCH_DIAGNOSTIC", "decision_use": "FORBIDDEN", "execution_authority": False,
          "trading_authorized": False, "readiness_input": False}
DEFAULTS = {"window": 120, "series": "log_close", "max_degree": 3, "surface_degree": 2,
            "max_lag": 24, "max_dim": 6, "lag_rule": "acf", "topology": True}
LIMITS = {"window": (MIN_POINTS, 480), "max_degree": (1, 4), "surface_degree": (1, 3),
          "max_lag": (4, 32), "max_dim": (2, 6)}
SERIES = ("log_close", "log_return")


def params_of(raw):
    """Defaults merged with validated caller params; typed refusal otherwise."""
    if raw is None:
        raw = {}
    if type(raw) is not dict or not set(raw) <= set(DEFAULTS):
        raise GeometryError("INVALID_PARAMS", ",".join(sorted(map(str, set(raw) - set(DEFAULTS))))
                            if type(raw) is dict else "")
    out = dict(DEFAULTS)
    for key, value in raw.items():
        if key in LIMITS:
            lo, hi = LIMITS[key]
            if type(value) is not int or not lo <= value <= hi:
                raise GeometryError("PARAM_OUT_OF_RANGE", f"{key} must be an integer {lo}..{hi}")
        elif key == "series":
            if value not in SERIES:
                raise GeometryError("PARAM_OUT_OF_RANGE", "series")
        elif key == "lag_rule":
            if value not in ("acf", "ami"):
                raise GeometryError("PARAM_OUT_OF_RANGE", "lag_rule")
        elif key == "topology" and type(value) is not bool:
            raise GeometryError("PARAM_OUT_OF_RANGE", "topology")
        out[key] = value
    return out


def params_key(params):
    return json.dumps(params, sort_keys=True, separators=(",", ":"))


def prepare(history):
    """Validate the document and return its 1m rows keyed by open_time."""
    from math_backtest.market_store import MarketHistoryError, load_market_history
    if type(history) is not dict:
        raise GeometryError("INVALID_HISTORY")
    candles = history.get("candles_1m")
    if type(candles) is list and len(candles) > MAX_HISTORY_ROWS:
        raise GeometryError("HISTORY_TOO_LARGE", f"at most {MAX_HISTORY_ROWS} candles")
    aggregates = history.get("trade_aggregates_1m")
    if type(aggregates) is list and len(aggregates) > MAX_HISTORY_ROWS:
        raise GeometryError("HISTORY_TOO_LARGE", f"at most {MAX_HISTORY_ROWS} aggregates")
    derivatives = history.get("derivatives")
    if type(derivatives) is list and len(derivatives) > 4 * MAX_HISTORY_ROWS:
        raise GeometryError("HISTORY_TOO_LARGE", "derivatives")
    try:
        store = load_market_history(history)
    except MarketHistoryError as exc:
        raise GeometryError("INVALID_HISTORY", exc.code) from None
    symbol = history["symbol"]
    rows = {c.open_time: (c.open, c.high, c.low, c.close, c.volume)
            for c in store.iter_candles(symbol, "1m")}
    flow = {r["open_time"]: (r["buy_volume"], r["sell_volume"])
            for r in store.iter_public_trade_aggregates(symbol, "1m")}
    return {"symbol": symbol, "start_ms": history["start_ms"], "end_ms": history["end_ms"],
            "candles": rows, "flow": flow}


def window_input(prepared, end_ms, window):
    """The causal window ending at ``end_ms``: only rows with open_time <= end_ms."""
    if type(end_ms) is not int or end_ms % MINUTE_MS or not prepared["start_ms"] <= end_ms <= prepared["end_ms"]:
        raise GeometryError("INVALID_END", "end_ms must be a minute inside the history window")
    start = end_ms - (window - 1) * MINUTE_MS
    times = [t for t in range(max(start, prepared["start_ms"] // MINUTE_MS * MINUTE_MS), end_ms + 1, MINUTE_MS)]
    candles = [(t, prepared["candles"].get(t)) for t in times]
    flow = {t: prepared["flow"][t] for t in times if t in prepared["flow"]}
    return {"symbol": prepared["symbol"], "end_ms": end_ms, "window": window, "start_ms": start,
            "candles": candles, "flow": flow}


def input_digest(inputs):
    body = json.dumps([inputs["symbol"], inputs["start_ms"], inputs["end_ms"],
                       [[t, list(c) if c else None] for t, c in inputs["candles"]],
                       sorted([t, list(v)] for t, v in inputs["flow"].items())],
                      separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(body.encode()).hexdigest()


def _fill(candles):
    """Forward-fill missing minutes with the previous close (causal); leading
    missing minutes are dropped. Returns (times, rows, filled_count)."""
    times, rows, filled, last = [], [], 0, None
    for t, c in candles:
        if c is None:
            if last is None:
                continue
            c = (last, last, last, last, 0.0)
            filled += 1
        times.append(t)
        rows.append(c)
        last = c[3]
    return times, rows, filled


def _standardise(values):
    n = len(values)
    mean = sum(values) / n
    sd = sqrt(sum((v - mean) ** 2 for v in values) / n)
    if not sd > 1e-15:
        return None
    return [(v - mean) / sd for v in values]


def build_series(closes, kind):
    logs = [log(c) for c in closes]
    if kind == "log_return":
        return _standardise([b - a for a, b in zip(logs, logs[1:])]), 1
    n = len(logs)
    mx = (n - 1) / 2.0
    my = sum(logs) / n
    sxx = sum((i - mx) ** 2 for i in range(n))
    slope = sum((i - mx) * (v - my) for i, v in enumerate(logs)) / sxx
    return _standardise([v - (my + slope * (i - mx)) for i, v in enumerate(logs)]), 0


def volume_surface(times, rows, flow, time_bins=48, price_bins=32):
    """Time x price x volume, volume spread uniformly over each candle's range
    (an approximation: the document has no per-price volume), with buy-sell
    delta from trade aggregates where present."""
    n = len(rows)
    width = max(1, ceil(n / time_bins))
    cols = ceil(n / width)
    lo = min(r[2] for r in rows)
    hi = max(r[1] for r in rows)
    span = (hi - lo) or abs(hi) * 1e-6 or 1e-9
    volume = [[0.0] * price_bins for _ in range(cols)]
    delta = [[0.0] * price_bins for _ in range(cols)]
    for k, (t, r) in enumerate(zip(times, rows)):
        col = k // width
        low, high, vol = r[2], r[1], r[4]
        d = (flow[t][0] - flow[t][1]) if t in flow else 0.0
        a = (low - lo) / span * price_bins
        b = (high - lo) / span * price_bins
        if b - a < 1e-9:
            i = min(price_bins - 1, int(a))
            volume[col][i] += vol
            delta[col][i] += d
            continue
        for i in range(max(0, int(a)), min(price_bins, int(ceil(b)))):
            share = (min(b, i + 1) - max(a, i)) / (b - a)
            if share > 0:
                volume[col][i] += vol * share
                delta[col][i] += d * share
    return {"approximation": "UNIFORM_WITHIN_CANDLE_RANGE", "bin_minutes": width,
            "time_bins": cols, "price_bins": price_bins, "price_low": lo, "price_high": hi,
            "start_ms": times[0], "has_delta": bool(flow),
            "volume": [[_r(v) for v in row] for row in volume],
            "delta": [[_r(v) for v in row] for row in delta]}


def _r(value, digits=6):
    return round(value, digits) if type(value) is float else value


def _round_tree(value, digits=6):
    if type(value) is float:
        return round(value, digits)
    if type(value) is list:
        return [_round_tree(v, digits) for v in value]
    if type(value) is dict:
        return {k: _round_tree(v, digits) for k, v in value.items()}
    return value


def analyze_window(inputs, params):
    """One window -> result document (pure; deterministic for equal inputs)."""
    started = time.perf_counter()
    base = {"schema": RESULT_SCHEMA, **LABELS, "symbol": inputs["symbol"], "end_ms": inputs["end_ms"],
            "params": params, "input_sha256": input_digest(inputs)}
    times, rows, filled = _fill(inputs["candles"])
    window = {"start_ms": inputs["start_ms"], "end_ms": inputs["end_ms"], "minutes": inputs["window"],
              "points": len(rows), "filled_minutes": filled,
              "missing_leading_minutes": inputs["window"] - len(rows)}
    missing = (inputs["window"] - len(rows)) + filled
    if len(rows) < MIN_POINTS or missing > MAX_MISSING_SHARE * inputs["window"]:
        return {**base, "status": "INSUFFICIENT_DATA", "window": window}
    closes = [r[3] for r in rows]
    x, offset = build_series(closes, params["series"])
    if x is None:
        return {**base, "status": "FLAT_WINDOW", "window": window}
    series_times = times[offset:]
    n = len(x)
    max_lag = max(2, min(params["max_lag"], n // 8))
    tau, tau_method, ami, acf = embedding.choose_lag(x, max_lag, params["lag_rule"])
    max_dim = params["max_dim"]
    while max_dim > 2 and n - max_dim * tau < 24:
        max_dim -= 1
    try:
        fnn, fnn_points = embedding.false_nearest_neighbours(x, tau, max_dim)
        dim, dim_method = embedding.choose_dimension(fnn)
    except GeometryError:
        fnn, fnn_points, dim, dim_method = [], 0, None, "NOT_ENOUGH_POINTS"
    pts3, idx3 = embedding.delay_points(x, tau, 3)
    pts2, _ = embedding.delay_points(x, tau, 2)
    result = {**base, "status": "OK", "window": window,
              "series": {"kind": params["series"], "transform": "LINEAR_DETREND_THEN_ZSCORE"
                         if params["series"] == "log_close" else "ZSCORE", "length": n},
              "embedding": {"tau": tau, "tau_method": tau_method, "ami": ami, "acf": acf,
                            "fnn_fractions": fnn, "fnn_reference_points": fnn_points,
                            "dimension": dim, "dimension_method": dim_method,
                            "display_dimension": 3, "points": pts3,
                            "times": [series_times[i] for i in idx3]}}
    algebra = {}
    try:
        curve = algebraic.fit_implicit(pts2, params["max_degree"])
        curve["zero_set_segments"] = algebraic.zero_set_2d(curve, pts2)
        algebra["curve2d"] = curve
    except GeometryError as exc:
        algebra["curve2d"] = {"status": exc.code}
    try:
        surface = algebraic.fit_implicit(pts3, params["surface_degree"])
        surface["mesh"] = algebraic.zero_set_3d(surface, pts3)
        algebra["surface3d"] = surface
    except GeometryError as exc:
        algebra["surface3d"] = {"status": exc.code}
    result["algebraic"] = algebra
    result["ssa"] = ssa.analyze(x)
    try:
        price = shapes.analyze(closes)
        price["ellipse_polyline"] = shapes.ellipse_points(price.get("conic"))
    except GeometryError as exc:
        price = {"status": exc.code}
    result["shapes"] = price
    result["topology"] = topology.rips(pts3) if params["topology"] else None
    result["volume_surface"] = volume_surface(times, rows, inputs["flow"])
    result = _round_tree(result)
    result["compute_ms"] = round((time.perf_counter() - started) * 1000, 1)
    return result


def parse_request(request):
    if type(request) is not dict or request.get("schema") != REQUEST_SCHEMA:
        raise GeometryError("INVALID_GEOMETRY_REQUEST")
    if not set(request) <= {"schema", "history", "end_ms", "params", "background"}:
        raise GeometryError("INVALID_GEOMETRY_REQUEST", "unknown field")
    params = params_of(request.get("params"))
    background = request.get("background") or {}
    if type(background) is not dict or not set(background) <= {"windows", "step_minutes"}:
        raise GeometryError("INVALID_BACKGROUND")
    windows = background.get("windows", 0)
    step = background.get("step_minutes", 5)
    if type(windows) is not int or not 0 <= windows <= 60 or type(step) is not int or not 1 <= step <= 60:
        raise GeometryError("INVALID_BACKGROUND", "windows 0..60, step_minutes 1..60")
    prepared = prepare(request.get("history"))
    end_ms = request.get("end_ms", prepared["end_ms"])
    return prepared, end_ms, params, windows, step


def analyze(request):
    """Direct (no cache, no background) analysis of one request's window."""
    prepared, end_ms, params, _, _ = parse_request(request)
    return analyze_window(window_input(prepared, end_ms, params["window"]), params)
