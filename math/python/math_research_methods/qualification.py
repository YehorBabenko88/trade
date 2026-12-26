"""Qualification gate: a method is registered only after automated checks pass.

Checks (all on deterministic synthetic inputs):

* ``static``      declaration is well formed (types, units, lag >= 0, defaults valid);
* ``causality``   overwriting every input after bar t leaves outputs up to
                  ``t - lag_bars`` unchanged, and running on the truncated prefix
                  gives the same values (catches series paths and hidden state);
* ``consistency`` the optional ``series`` path equals ``at`` on prefixes;
* ``determinism`` two runs (with the global RNG reseeded) are identical;
* ``edge_cases``  flat, gapped (None) and short inputs never raise and give
                  only None or values of the declared type;
* ``produces``    the method yields at least one value on normal inputs;
* ``types``       every value honours the declared output type/unit/range;
* ``runtime``     the whole qualification stays within ``max_seconds`` of CPU time.

The digest binds the declaration, the check list and the (rounded) reference
outputs, so a changed implementation gets a new digest.
"""
from __future__ import annotations

import importlib.util
import json
import random
import re
import time
from dataclasses import dataclass
from hashlib import sha256

from . import synthetic
from . import typesys as T
from .engine import run_method

NAME = re.compile(r"[a-z][a-z0-9_]*\.[a-z0-9_]+")
VERSION = re.compile(r"\d+\.\d+\.\d+")


class QualificationError(ValueError):
    def __init__(self, name, check, detail=""):
        super().__init__(f"QUALIFICATION_FAILED:{name}:{check}" + (f":{detail}" if detail else ""))
        self.method = name
        self.check = check


class NotAvailable(ValueError):
    def __init__(self, name, dependency):
        super().__init__(f"{T.NOT_AVAILABLE}:{name}:{dependency}")
        self.method = name
        self.dependency = dependency


@dataclass(frozen=True)
class Qualification:
    digest: str
    checks: tuple
    seconds: float
    reference_points: int


def _round(v):
    if v is None or type(v) is str:
        return v
    return float(f"{v:.9g}")


def _static(spec):
    if not NAME.fullmatch(spec.name) or not VERSION.fullmatch(spec.version) or not spec.family:
        raise QualificationError(spec.name, "static", "name/version/family")
    if type(spec.lag_bars) is not int or spec.lag_bars < 0:
        raise QualificationError(spec.name, "static", "lag_bars")
    if not spec.inputs or spec.output.type not in T.ALL_TYPES or spec.output.unit not in T.UNITS:
        raise QualificationError(spec.name, "static", "types")
    for port in spec.inputs:
        if not port.types or any(t not in T.ALL_TYPES for t in port.types) or not port.units <= set(T.UNITS):
            raise QualificationError(spec.name, "static", f"port {port.name}")
    if (spec.output.unit == "label") != bool(spec.output.labels) or (spec.output.unit == "label") != (
            spec.output.type == T.REGIME_LABEL):
        raise QualificationError(spec.name, "static", "labels")
    try:
        params = spec.resolve()
    except ValueError as exc:
        raise QualificationError(spec.name, "static", str(exc))
    lb = spec.lookback_bars(params)
    if lb is not None and lb < 1:
        raise QualificationError(spec.name, "static", "lookback")
    return params


def _same(a, b):
    if a is None or b is None or type(a) is str or type(b) is str:
        return a == b
    return a == b or abs(a - b) <= 1e-9 * max(1.0, abs(a), abs(b))


def _check_types(spec, values, where):
    for v in values:
        if not spec.output.honours(v):
            raise QualificationError(spec.name, "types", f"{where}:{v!r}")


def qualify(spec, max_points=640):
    """Run every check; return a Qualification or raise QualificationError /
    NotAvailable (optional dependency missing)."""
    started = time.thread_time()          # the cost of the method, not how busy the machine is
    if spec.optional_dependency and importlib.util.find_spec(spec.optional_dependency) is None:
        raise NotAvailable(spec.name, spec.optional_dependency)
    params = _static(spec)
    warm = spec.warmup_bars(params)
    n = min(max_points, max(160, warm + 96))
    if warm + 24 > n:
        raise QualificationError(spec.name, "static", "warmup exceeds the qualification bound")
    lag = spec.lag_bars
    cuts = sorted({warm + 4, (warm + n) // 2, n - 12})
    sample = sorted({i for c in cuts for i in (c - 2, c - 1, c, c + 1)} | set(range(n - 6, n)))
    sample = [i for i in sample if 0 <= i < n]
    base = synthetic.port_inputs(spec, n, seed=1)

    def run(inputs, indices=sample):
        try:
            return run_method(spec, inputs, params, indices)
        except Exception as exc:  # any crash is a failed qualification
            raise QualificationError(spec.name, "crash", f"{type(exc).__name__}: {exc}"[:200])

    random.seed(11)
    ref = run(base)
    _check_types(spec, ref, "reference")
    if all(ref[i] is None for i in sample):
        raise QualificationError(spec.name, "produces", "no value on normal inputs")
    checks = ["static", "produces", "types"]

    # Causality: overwrite the future in two ways; earlier outputs must not move.
    other = synthetic.port_inputs(spec, n, seed=97)
    for t in cuts:
        for future in (other, synthetic.port_inputs(spec, n, seed=1, kind="flat")):
            changed = [x[:t + 1] + y[t + 1:] for x, y in zip(base, future)]
            out = run(changed)
            for i in sample:
                if i <= t - lag and not _same(out[i], ref[i]):
                    raise QualificationError(spec.name, "causality", f"t={t} i={i}")
        prefix = run([x[:t + 1] for x in base], [i for i in sample if i <= t])
        for i in sample:
            if i <= t - lag and not _same(prefix[i], ref[i]):
                raise QualificationError(spec.name, "causality", f"prefix t={t} i={i}")
    checks.append("causality")

    if spec.series is not None:
        lb = spec.lookback_bars(params)
        # A full-prefix ``at`` re-runs the whole series: check it at the cuts only.
        for i in (sample if lb is not None else [c for c in cuts + [n - 1] if c < n]):
            lo = 0 if lb is None else max(0, i + 1 - lb)
            try:
                value = spec.at([x[lo:i + 1] for x in base], params)
            except Exception as exc:
                raise QualificationError(spec.name, "crash", f"at: {type(exc).__name__}")
            if not _same(value, ref[i]):
                raise QualificationError(spec.name, "consistency", f"i={i}")
        checks.append("consistency")

    random.seed(12345)
    again = run(synthetic.port_inputs(spec, n, seed=1))
    if any(not _same(a, b) for a, b in zip(again, ref)):
        raise QualificationError(spec.name, "determinism")
    checks.append("determinism")

    flat = synthetic.port_inputs(spec, n, seed=1, kind="flat")
    _check_types(spec, run(flat), "flat")
    gapped = [list(x) for x in base]
    for x in gapped:
        for i in (1, n // 3, n // 2, n - 3, n - 1):
            x[i] = None
    _check_types(spec, run(gapped), "gaps")
    for m in sorted({0, 1, 2, max(3, warm // 2), max(3, warm - 1)}):
        short = [x[:m] for x in base]
        _check_types(spec, run(short, list(range(m))), f"short{m}")
    checks.append("edge_cases")

    seconds = time.thread_time() - started
    if seconds >= spec.max_seconds:
        raise QualificationError(spec.name, "runtime", f"{seconds:.2f}s>{spec.max_seconds}s")
    checks.append("runtime")
    body = {"method": {k: v for k, v in spec.describe().items() if k not in ("qualification_digest", "status")},
            "checks": checks, "points": n, "sample": sample,
            "reference": [_round(ref[i]) for i in sample]}
    digest = sha256(json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
    return Qualification(digest, tuple(checks), round(seconds, 4), n)
