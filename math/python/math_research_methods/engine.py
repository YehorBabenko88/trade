"""Evaluate methods and typed chains over aligned bar series (causal by construction).

A chain is a list of steps ``{"method": name, "params": {...}}``. Step 0 takes
every input from the sources; step ``k > 0`` takes its first input from the
output of step ``k - 1`` and the rest from the sources. Each step's output is
shifted by its ``lag_bars``, so index ``i`` of every intermediate series holds
only values already known at the close of bar ``i``.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from hashlib import sha256

from . import typesys as T

MAX_CHAIN_DEPTH = 6
MAX_BARS = 4096


@dataclass(frozen=True)
class Binding:
    method: str
    params: dict
    sources: tuple      # per port: source type name, or None = previous step
    output: tuple       # (type, unit)
    lag_bars: int
    lookback: object    # int | None


@dataclass(frozen=True)
class ChainPlan:
    steps: tuple        # tuple[Binding]
    output_type: str
    output_unit: str
    total_lag: int
    chain_id: str

    def describe(self):
        return {"chain_id": self.chain_id, "output": {"type": self.output_type, "unit": self.output_unit},
                "total_lag_bars": self.total_lag,
                "steps": [{"method": b.method, "params": b.params,
                           "inputs": ["<previous>" if s is None else s for s in b.sources],
                           "output": {"type": b.output[0], "unit": b.output[1]}, "lag_bars": b.lag_bars}
                          for b in self.steps]}


def normalise_chain(chain):
    """Accept ["name", ...] or [{"method": name, "params": {...}}, ...]."""
    if type(chain) is str:
        chain = [s for s in chain.split(">") if s]
    if type(chain) is not list or not 1 <= len(chain) <= MAX_CHAIN_DEPTH:
        raise ValueError("CHAIN_SHAPE")
    out = []
    for step in chain:
        if type(step) is str:
            step = {"method": step}
        if (type(step) is not dict or not set(step) <= {"method", "params"} or type(step.get("method")) is not str
                or type(step.get("params", {})) is not dict):
            raise ValueError("CHAIN_STEP")
        out.append({"method": step["method"], "params": dict(step.get("params", {}))})
    return out


def chain_id(steps):
    raw = json.dumps(steps, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return sha256(raw.encode()).hexdigest()


def bind_source(port, source_units):
    """The source type that feeds ``port``: the first accepted type available."""
    for type_name in port.types:
        unit = source_units.get(type_name)
        if unit is not None and port.accepts(type_name, unit):
            return type_name
    return None


def plan_chain(specs, chain, source_units, max_lag=16):
    """Type-check a chain against available sources. ``specs`` maps a name to
    its MethodSpec; ``source_units`` maps an available source type to its unit."""
    steps = normalise_chain(chain)
    bindings = []
    previous = None
    lag = 0
    for k, step in enumerate(steps):
        spec = specs(step["method"])
        params = spec.resolve(step["params"])
        sources = []
        for j, port in enumerate(spec.inputs):
            if k > 0 and j == 0:
                if not port.accepts(*previous):
                    raise ValueError(f"CHAIN_TYPE_MISMATCH:{k}:{previous[0]}/{previous[1]}->{spec.name}")
                sources.append(None)
                continue
            bound = bind_source(port, source_units)
            if bound is None:
                raise ValueError(f"CHAIN_UNBOUND_INPUT:{k}:{spec.name}:{port.name}")
            sources.append(bound)
        lag += spec.lag_bars
        previous = (spec.output.type, spec.output.unit)
        bindings.append(Binding(spec.name, params, tuple(sources), previous, spec.lag_bars,
                                spec.lookback_bars(params)))
    if lag > max_lag:
        raise ValueError("CHAIN_AVAILABILITY_LAG")
    resolved = [{"method": b.method, "params": b.params} for b in bindings]
    return ChainPlan(tuple(bindings), previous[0], previous[1], lag, chain_id(resolved))


def run_method(spec, inputs, params, indices=None):
    """Values of ``spec`` at ``indices`` (default all), each from its prefix only."""
    n = len(inputs[0]) if inputs else 0
    if any(len(x) != n for x in inputs):
        raise ValueError("MISALIGNED_INPUTS")
    if spec.series is not None:
        values = list(spec.series(inputs, params))
        if len(values) != n:
            raise ValueError("SERIES_LENGTH")
        if indices is None:
            return values
        keep = set(indices)
        return [v if i in keep else None for i, v in enumerate(values)]
    lb = spec.lookback_bars(params)
    out = [None] * n
    for i in (range(n) if indices is None else indices):
        lo = 0 if lb is None else max(0, i + 1 - lb)
        out[i] = spec.at([x[lo:i + 1] for x in inputs], params)
    return out


def shift(values, lag):
    if lag <= 0:
        return list(values)
    return [None] * min(lag, len(values)) + list(values[:max(0, len(values) - lag)])


def evaluate_plan(specs, plan, sources, points=None):
    """Run a planned chain. ``sources`` maps type -> series. Returns the final
    (lag-shifted) series with values only for the last ``points`` indices."""
    first = next(iter(sources.values()))
    n = len(first)
    if n > MAX_BARS:
        raise ValueError("TOO_MANY_BARS")
    points = n if points is None else max(0, min(points, n))
    need = [0] * len(plan.steps)
    need[-1] = n - points
    for k in range(len(plan.steps) - 1, 0, -1):
        lb = plan.steps[k].lookback
        need[k - 1] = 0 if lb is None else max(0, need[k] - lb + 1 - plan.steps[k - 1].lag_bars)
    previous = None
    for k, b in enumerate(plan.steps):
        spec = specs(b.method)
        inputs = [previous if s is None else sources[s] for s in b.sources]
        values = run_method(spec, inputs, b.params, range(need[k], n))
        previous = shift(values, b.lag_bars)
    return previous


def source_units_of(sources_typed):
    return {t: unit for t, (unit, _) in sources_typed.items()}


def is_numeric(unit):
    return unit != "label"


SOURCE_UNITS = T.SOURCE_UNITS
