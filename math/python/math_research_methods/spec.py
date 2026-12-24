"""Declarations of research methods: ports, parameters and the method itself.

A method is a pure function of a *prefix* of its inputs. ``at(inputs, params)``
returns the value at the last index of the given prefix. A method may also
provide ``series(inputs, params)``: every prefix value in one pass, which must
equal ``at`` on every prefix (the qualification gate checks this).

``lag_bars`` (availability): the value labelled with bar ``i`` is known at
the close of bar ``i + lag_bars``. ``0`` means "known at the close of the last
input bar". Engines shift outputs by ``lag_bars`` so that downstream methods
and forecasts only ever see values that were already known. A negative lag
(lookahead) cannot be registered.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from . import typesys as T


@dataclass(frozen=True)
class Port:
    """One input: accepted value types and units (the first type is preferred
    when a planner binds sources)."""
    name: str
    types: tuple
    units: frozenset

    def accepts(self, type_name, unit):
        return type_name in self.types and unit in self.units

    def describe(self):
        return {"name": self.name, "types": list(self.types), "units": sorted(self.units)}


@dataclass(frozen=True)
class Output:
    type: str
    unit: str
    labels: tuple = ()      # allowed labels when unit == "label"
    lo: float | None = None  # declared range of finite outputs (checked)
    hi: float | None = None

    def describe(self):
        out = {"type": self.type, "unit": self.unit}
        if self.labels:
            out["labels"] = list(self.labels)
        if self.lo is not None or self.hi is not None:
            out["range"] = [self.lo, self.hi]
        return out

    def honours(self, value):
        """Whether one output value has the declared type (None = not available)."""
        if value is None:
            return True
        if self.unit == "label":
            return type(value) is str and value in self.labels
        if type(value) not in (int, float) or isinstance(value, bool) or not math.isfinite(value):
            return False
        if self.lo is not None and value < self.lo - 1e-12:
            return False
        if self.hi is not None and value > self.hi + 1e-12:
            return False
        return True


@dataclass(frozen=True)
class Param:
    default: object
    lo: float | None = None
    hi: float | None = None
    choices: tuple = ()

    def check(self, name, value):
        if self.choices:
            if value not in self.choices:
                raise ValueError(f"METHOD_PARAM:{name}")
            return value
        if type(self.default) is int:
            if type(value) is not int:
                raise ValueError(f"METHOD_PARAM:{name}")
        elif type(value) not in (int, float) or isinstance(value, bool) or not math.isfinite(value):
            raise ValueError(f"METHOD_PARAM:{name}")
        if (self.lo is not None and value < self.lo) or (self.hi is not None and value > self.hi):
            raise ValueError(f"METHOD_PARAM:{name}")
        return float(value) if type(self.default) is float else value

    def describe(self):
        out = {"default": self.default}
        if self.choices:
            out["choices"] = list(self.choices)
        else:
            out["range"] = [self.lo, self.hi]
        return out


@dataclass(frozen=True)
class MethodSpec:
    name: str
    version: str
    family: str
    inputs: tuple            # tuple[Port]
    output: Output
    at: object               # (inputs: list[list], params: dict) -> value | None
    params: dict = field(default_factory=dict)   # name -> Param
    lag_bars: int = 0
    lookback: object = None  # (params) -> bars of each input passed to ``at``; None = full prefix
    warmup: object = None    # (params) -> bars before the first non-None value is possible
    fitted: bool = False     # parameters are estimated on the prefix
    fit_window: str = "none"  # how the fit window is chosen (documentation, part of provenance)
    series: object = None    # optional fast path (inputs, params) -> list, same as ``at`` on prefixes
    description: str = ""
    provenance: dict = field(default_factory=dict)
    max_seconds: float = 5.0  # qualification runtime bound on the reference series
    optional_dependency: str | None = None

    def resolve(self, params=None):
        """Validated parameters with defaults filled in (unknown keys refused)."""
        params = {} if params is None else params
        if type(params) is not dict or not set(params) <= set(self.params):
            raise ValueError(f"METHOD_PARAMS:{self.name}")
        return {k: p.check(k, params.get(k, p.default)) for k, p in sorted(self.params.items())}

    def lookback_bars(self, params):
        return None if self.lookback is None else int(self.lookback(params))

    def warmup_bars(self, params):
        if self.warmup is not None:
            return int(self.warmup(params))
        lb = self.lookback_bars(params)
        return 1 if lb is None else lb

    def describe(self, digest=None, status="QUALIFIED"):
        defaults = self.resolve()
        return {"name": self.name, "version": self.version, "family": self.family,
                "inputs": [p.describe() for p in self.inputs], "output": self.output.describe(),
                "lag_bars": self.lag_bars, "params": {k: p.describe() for k, p in sorted(self.params.items())},
                "lookback_bars": self.lookback_bars(defaults), "warmup_bars": self.warmup_bars(defaults),
                "fitted": self.fitted, "fit_window": self.fit_window, "description": self.description,
                "provenance": dict(self.provenance), "optional_dependency": self.optional_dependency,
                "qualification_digest": digest, "status": status}


def numeric(*units):
    return frozenset(units) if units else T.CONTINUOUS


def port(name, *types, units=None):
    if units is None:
        units = frozenset(T.SOURCE_UNITS[t] for t in types if t in T.SOURCE_UNITS) or T.CONTINUOUS
    return Port(name, tuple(types), frozenset(units))
