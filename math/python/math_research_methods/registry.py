"""Typed, versioned registry of research methods with a qualification gate.

Methods are declared once (``nodes/*``) and qualified lazily, on first use,
by :func:`math_research_methods.qualification.qualify`. A method that fails
qualification is refused for every later use; a method whose optional
dependency is missing is listed as ``NOT_AVAILABLE``.
"""
from __future__ import annotations

import threading

from . import mappings
from . import typesys as T
from .engine import MAX_CHAIN_DEPTH, evaluate_plan, is_numeric, plan_chain
from .qualification import NotAvailable, QualificationError, qualify

API = "math.methods.registry.v1"


class Registry:
    def __init__(self):
        self._specs = {}
        self._state = {}       # name -> ("QUALIFIED", Qualification) | ("REFUSED", reason) | ("NOT_AVAILABLE", dep)
        self._lock = threading.RLock()

    # -- registration ----------------------------------------------------------
    def declare(self, spec):
        """Add a declaration; it is qualified on first use."""
        with self._lock:
            if spec.name in self._specs:
                raise ValueError(f"DUPLICATE_METHOD:{spec.name}")
            self._specs[spec.name] = spec

    def register(self, spec):
        """Declare and qualify now; raises QualificationError / NotAvailable."""
        self.declare(spec)
        return self.qualification(spec.name)

    def qualification(self, name):
        with self._lock:
            if name not in self._specs:
                raise ValueError(f"UNKNOWN_METHOD:{name}")
            state = self._state.get(name)
            if state is None:
                spec = self._specs[name]
                try:
                    state = ("QUALIFIED", qualify(spec))
                except NotAvailable as exc:
                    state = (T.NOT_AVAILABLE, exc.dependency)
                except QualificationError as exc:
                    state = ("REFUSED", str(exc))
                self._state[name] = state
        if state[0] == "QUALIFIED":
            return state[1]
        if state[0] == T.NOT_AVAILABLE:
            raise NotAvailable(name, state[1])
        raise QualificationError(name, "refused", state[1])

    def get(self, name):
        """The qualified spec, or ValueError (unknown, refused, not available)."""
        self.qualification(name)
        return self._specs[name]

    def status(self, name):
        try:
            self.qualification(name)
            return "QUALIFIED"
        except NotAvailable:
            return T.NOT_AVAILABLE
        except QualificationError:
            return "REFUSED"

    def names(self):
        return sorted(self._specs)

    def qualify_all(self):
        return {name: self.status(name) for name in self.names()}

    def describe(self):
        self.qualify_all()
        methods = []
        for name in self.names():
            state = self._state[name]
            digest = state[1].digest if state[0] == "QUALIFIED" else None
            entry = self._specs[name].describe(digest, state[0])
            if state[0] == "QUALIFIED":
                entry["qualification"] = {"checks": list(state[1].checks), "seconds": state[1].seconds,
                                          "reference_points": state[1].reference_points}
            elif state[0] == "REFUSED":
                entry["refusal"] = state[1]
            methods.append(entry)
        return {"schema": API, "types": list(T.ALL_TYPES), "source_types": list(T.SOURCE_TYPES),
                "units": list(T.UNITS), "methods": methods,
                "mappings": [{"name": m.name, "version": m.version, "description": m.description}
                             for m in mappings.MAPPINGS.values()],
                "execution_authority": False, "trading_authorized": False}

    # -- chains ------------------------------------------------------------------
    def plan(self, chain, source_units, max_lag=16):
        return plan_chain(self.get, chain, source_units, max_lag)

    def evaluate(self, chain, sources_typed, points=None, max_lag=16):
        """``sources_typed``: type -> (unit, series). Returns (plan, values)."""
        plan = self.plan(chain, {t: u for t, (u, _) in sources_typed.items()}, max_lag)
        values = evaluate_plan(self.get, plan, {t: s for t, (_, s) in sources_typed.items()}, points)
        return plan, values

    def enumerate_chains(self, source_units, max_depth=2, budget=1000, end_types=(T.SCALAR_FEATURE,),
                         families=None, numeric_only=True, max_nodes=2_000_000):
        """All type-valid chains (default parameters, no repeated method) up to
        ``max_depth``. Returns the exact count (or a lower bound if ``max_nodes``
        DFS nodes were visited), and the first ``budget`` chains."""
        if type(max_depth) is not int or not 1 <= max_depth <= MAX_CHAIN_DEPTH:
            raise ValueError("CHAIN_DEPTH")
        if type(budget) is not int or not 0 <= budget <= 100_000:
            raise ValueError("CHAIN_BUDGET")
        names = []
        for name in self.names():
            if self.status(name) != "QUALIFIED":
                continue
            spec = self._specs[name]
            if families is not None and not any(spec.family == f or spec.family.startswith(f + ":")
                                                for f in families):
                continue
            names.append(name)
        specs = {n: self._specs[n] for n in names}

        def sources_ok(spec, skip_first):
            for j, port in enumerate(spec.inputs):
                if skip_first and j == 0:
                    continue
                if not any(t in source_units and port.accepts(t, source_units[t]) for t in port.types):
                    return False
            return True
        starters = [n for n in names if sources_ok(specs[n], False)]
        followers = {n: sources_ok(specs[n], True) for n in names}
        count = 0
        visited = 0
        found = []
        truncated = False

        def done(spec):
            return spec.output.type in end_types and (not numeric_only or is_numeric(spec.output.unit))

        def dfs(chain, out):
            nonlocal count, visited, truncated
            visited += 1
            if visited > max_nodes:
                truncated = True
                return
            if done(specs[chain[-1]]):
                count += 1
                if len(found) < budget:
                    found.append(list(chain))
            if len(chain) == max_depth:
                return
            for n in names:
                if n in chain or not followers[n]:
                    continue
                if specs[n].inputs[0].accepts(*out):
                    chain.append(n)
                    dfs(chain, (specs[n].output.type, specs[n].output.unit))
                    chain.pop()
                    if truncated:
                        return
        for n in starters:
            dfs([n], (specs[n].output.type, specs[n].output.unit))
            if truncated:
                break
        return {"count": count, "count_is_lower_bound": truncated, "returned": len(found),
                "max_depth": max_depth, "chains": found, "methods_considered": len(names),
                "sources": dict(sorted(source_units.items()))}


def _declared():
    from .nodes import (book, composition, cross, derivatives, distribution, geometry, levels, microstructure, regimes, spectral,
                        timeseries, volatility)
    out = []
    for module in (timeseries, volatility, regimes, spectral, geometry, cross, microstructure, derivatives, levels,
                   book, distribution):
        out.extend(module.METHODS)
    out.extend(composition.build())
    return out


_DEFAULT = None
_DEFAULT_LOCK = threading.Lock()


def default_registry():
    """The process-wide registry of built-in methods (qualified lazily)."""
    global _DEFAULT
    with _DEFAULT_LOCK:
        if _DEFAULT is None:
            reg = Registry()
            for spec in _declared():
                reg.declare(spec)
            _DEFAULT = reg
        return _DEFAULT
