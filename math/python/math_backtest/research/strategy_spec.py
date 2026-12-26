"""A typed, declarative and versioned strategy specification.

A :class:`StrategySpec` turns a research hypothesis into a COMPLETE strategy
description: which data it needs, which math links (features) it computes,
when it enters, exits, abstains, how it sizes a position and which cost model
prices its fills. It is data, never code: every field is a closed JSON value,
and the canonical JSON encoding (sorted keys, compact, ASCII, no NaN) gives a
stable ``spec_sha256``.

``lineage_sha256`` identifies the hypothesis FAMILY: the structure of the
strategy without its tunable numbers (thresholds, exit levels, search grid,
sizing, costs, name). Two specs that differ only in tuned values share a
lineage. The experiment protocol uses the lineage to refuse re-tuning against
a final holdout that was already revealed.

Converters build a spec from the hypothesis definitions that exist in the
system:

* ``from_series_composition``: Grid ``series-composition-v1`` hypotheses
  (selected composition method + timeframe + window) -> linear forecast of the
  next-bar return from the feature, fitted strictly on each training window;
* ``from_combinatorial``: Grid ``combinatorial-v1`` token hypotheses
  (micro-geometry consensus events) -> event-token entries;
* ``from_geometry_dsl``: the research-lab DSL (``math_geometry.hypothesis``,
  ``kind=method`` clauses) -> threshold entries.

No field grants execution or trading authority.
"""
from __future__ import annotations

from dataclasses import dataclass
import copy
import hashlib
import itertools
import json
import math
import re

SPEC_SCHEMA = "math.strategy.spec.v1"
SOURCE_KINDS = ("series-composition-v1", "combinatorial-v1", "geometry-dsl-v1", "strategy-spec-v1")
TIMEFRAMES = {"1m": 60_000, "3m": 180_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000,
              "1h": 3_600_000, "4h": 14_400_000}
ENTRY_MODES = ("threshold", "linear_forecast", "event_tokens")
SIDES = ("long", "short", "both")
OPS = (">", "<")
THRESHOLD_KINDS = ("value", "train_quantile", "train_zscore")
SIZING_MODES = ("fixed_fraction", "vol_target")
FUNDING_MODES = ("data", "assume", "none")
MAX_FEATURES = 4
MAX_CONDITIONS = 3
MAX_SEARCH_DIMS = 3
MAX_SEARCH_CANDIDATES = 32
MAX_SYMBOLS = 16
_ID = re.compile(r"^[a-z][a-z0-9_.:-]{0,63}$")
_FEATURE_ID = re.compile(r"^[a-z][a-z0-9_]{0,15}$")
_SYMBOL = re.compile(r"^[A-Z0-9]{2,30}$")
_TOKEN = re.compile(r"^[A-Za-z0-9_.:=|-]{1,64}$")
_SEARCH_PATH = re.compile(r"^(entry\.conditions\.[0-2]\.threshold|entry\.forecast\.min_edge_bps|"
                          r"exit\.take_profit_bps|exit\.stop_loss_bps|exit\.max_holding_bars)$")

# The Grid paper terminal's default account (grid/paper_engine.Policy and
# paper_accounts 'default'); Math PAPER_POLICY_DEFAULTS uses the same taker fee
# and slippage. Spread is an explicit, bounded assumption used ONLY when no
# stored book is available; results flag it.
DEFAULT_COST_MODEL = {
    "id": "grid-paper-v1", "maker_fee_rate": 0.0002, "taker_fee_rate": 0.0006,
    "fallback_half_spread_bps": 1.0, "fallback_slippage_bps": 2.0, "latency_bars": 1,
    "funding": "data", "assumed_funding_bps_per_8h": 1.0, "max_book_participation": None,
    "perpetual": True,
}
DEFAULT_SIZING = {"mode": "vol_target", "fraction": 1.0, "target_annual_vol": 0.10,
                  "vol_lookback_bars": 64, "max_leverage": 2.0, "capital": 10_000.0}
DEFAULT_EXIT = {"take_profit_bps": None, "stop_loss_bps": None, "max_holding_bars": 1,
                "exit_on_signal_flip": False}
DEFAULT_ABSTAIN = {"skip_regimes": [], "max_spread_bps": None, "min_vol_bps": None, "max_vol_bps": None}


class SpecError(ValueError):
    """A refused specification; ``code`` is a stable reason."""

    def __init__(self, code, detail=""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


def canonical_bytes(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                      allow_nan=False).encode("ascii")


def sha256_of(value):
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def _num(value, code, lo=None, hi=None, *, integer=False, optional=False):
    if value is None and optional:
        return None
    if isinstance(value, bool) or type(value) not in ((int,) if integer else (int, float)):
        raise SpecError(code, "number required")
    if not math.isfinite(value):
        raise SpecError(code, "finite number required")
    if (lo is not None and value < lo) or (hi is not None and value > hi):
        raise SpecError(code, f"out of range [{lo}, {hi}]")
    return int(value) if integer else float(value)


def _closed(raw, allowed, code):
    if type(raw) is not dict:
        raise SpecError(code, "object required")
    unknown = set(raw) - set(allowed)
    if unknown:
        raise SpecError("UNKNOWN_FIELD", f"{code}:{','.join(sorted(map(str, unknown)))}"[:120])
    return raw


def method_catalog():
    """Scalar composition methods (public ``series_composition.METHODS``)."""
    from .series_composition import METHODS
    return {k: v for k, v in METHODS.items() if k != "shape"}


def method_closure(keys):
    """Methods needed to evaluate ``keys``, parents first (DAG order)."""
    from .series_composition import METHODS
    out, done, visiting = [], {"returns", "peer_returns"}, set()

    def visit(key):
        if key in done:
            return
        if key in visiting or key not in METHODS:
            raise SpecError("INVALID_METHOD_GRAPH", str(key))
        visiting.add(key)
        for parent in METHODS[key].parents:
            visit(parent)
        visiting.discard(key)
        done.add(key)
        out.append(key)
    for key in keys:
        visit(key)
    return out


def needs_peer(key):
    from .series_composition import METHODS
    stack, seen = [key], set()
    while stack:
        k = stack.pop()
        if k == "peer_returns":
            return True
        if k in seen or k not in METHODS:
            continue
        seen.add(k)
        stack.extend(METHODS[k].parents)
    return False


# Registry chains (``math_research_methods``) as strategy features. The
# sources a spec can feed: bars always; the peer pair only with a peer symbol;
# the trade tape / book only when the spec declares it requires them; the
# perpetual-swap state (funding, open interest, long/short ratio, premium)
# when the spec requires ``funding`` (stored derivatives).
# ``LevelSet`` is built from the bars themselves (``math_research_methods.levels_source``),
# so every spec has it; the per-minute order-book features (``BookFeatures``)
# come with ``book``; the per-bar footprint with ``footprint``.
CHAIN_BAR_SOURCES = {"PriceSeries": "price", "ReturnSeries": "bps", "OHLCSeries": "price", "VolumeSeries": "volume",
                     "LevelSet": "price"}
MAX_CHAIN_STEPS = 3
# requires key -> source types it makes available (``data.requires``)
REQUIRES_SOURCES = {"trades": {"TradeTape": "volume"},
                    "book": {"BookSnapshotSeries": "price", "BookFeatures": "dimensionless"},
                    "funding": {"DerivativesSeries": "dimensionless"},
                    "footprint": {"FootprintSeries": "volume"}}
# requires keys that appear in a normalized spec only when true (added after
# specs were first hashed: omitting them keeps every older spec_sha256).
OPTIONAL_REQUIRES = ("footprint",)
# Exit fields that appear only when set (same reason).
OPTIONAL_EXIT = ("take_profit_feature", "stop_loss_feature")


def chain_sources(has_peer, requires):
    units = dict(CHAIN_BAR_SOURCES)
    if has_peer:
        units["MultiSeries"] = "price"
    for key, types in REQUIRES_SOURCES.items():
        if requires.get(key):
            units.update(types)
    return units


def requires_for_types(types):
    """``data.requires`` flags (and peer need) for chain input source types."""
    out = {key: any(t in sources for t in types) for key, sources in REQUIRES_SOURCES.items()}
    return out, "MultiSeries" in types


def chain_feature(fid, chain, has_peer, requires):
    """Normalized registry-chain feature ``{"id", "chain": [{method, params}], "chain_id"}``.

    The chain must type-check against the sources the spec provides, end in a
    numeric ``ScalarFeature`` and use only QUALIFIED methods (causality is part
    of qualification). Unknown, refused or unavailable methods are refused."""
    try:
        from math_research_methods import default_registry
        from math_research_methods.engine import normalise_chain
    except ImportError:  # pragma: no cover - the registry ships with math
        raise SpecError("CHAIN_REGISTRY_UNAVAILABLE") from None
    try:
        steps = normalise_chain(chain)
    except ValueError as exc:
        raise SpecError("BAD_CHAIN", str(exc)[:60]) from None
    if len(steps) > MAX_CHAIN_STEPS:
        raise SpecError("BAD_CHAIN", f"at most {MAX_CHAIN_STEPS} steps")
    registry = default_registry()
    for step in steps:
        if step["method"] not in registry.names():
            raise SpecError("UNKNOWN_METHOD", step["method"][:40])
        status = registry.status(step["method"])
        if status != "QUALIFIED":
            raise SpecError("METHOD_" + status, step["method"][:40])
    try:
        plan = registry.plan(steps, chain_sources(has_peer, requires))
    except ValueError as exc:
        raise SpecError("CHAIN_REFUSED", str(exc)[:80]) from None
    if plan.output_type != "ScalarFeature" or plan.output_unit == "label":
        raise SpecError("CHAIN_NOT_NUMERIC", f"{plan.output_type}/{plan.output_unit}")
    return {"id": fid, "chain": [{"method": b.method, "params": b.params} for b in plan.steps],
            "chain_id": plan.chain_id}


CHAIN_EMBARGO_CAP = 512


def chain_lookback(f):
    """Bars of history a chain feature reads at one bar (sum of step lookbacks
    and lags; full-prefix steps count as ``CHAIN_EMBARGO_CAP``)."""
    from math_research_methods import default_registry
    total = 0
    registry = default_registry()
    for step in f["chain"]:
        spec = registry.get(step["method"])
        lb = spec.lookback_bars(spec.resolve(step["params"]))
        total += (CHAIN_EMBARGO_CAP if lb is None else lb) + spec.lag_bars
    return min(CHAIN_EMBARGO_CAP, max(1, total))


def feature_identity(f):
    """Structure of one feature for the lineage (tuned values excluded)."""
    if "chain" in f:
        return [f["id"], "chain", f["chain_id"]]
    return [f["id"], f["method"], f["window"]]


def feature_key(f):
    """Cache key of a feature series (computed once per symbol)."""
    if "chain" in f:
        return ("chain", f["chain_id"])
    return (f["method"], f["window"])


def feature_label(f):
    if "chain" in f:
        return ">".join(s["method"] for s in f["chain"])
    return f["method"]


@dataclass(frozen=True)
class StrategySpec:
    """An immutable normalized spec; ``document()`` returns a fresh copy."""
    canonical: bytes

    def document(self):
        return json.loads(self.canonical)

    @property
    def spec_sha256(self):
        return hashlib.sha256(self.canonical).hexdigest()

    @property
    def lineage_sha256(self):
        return sha256_of(lineage_projection(self.document()))

    def __getitem__(self, key):
        return self.document()[key]


def lineage_projection(doc):
    """Structure of a spec without tuned values: the hypothesis family."""
    entry = doc["entry"]
    return {"schema": doc["schema"], "source": doc["source"], "timeframe": doc["data"]["timeframe"],
            "features": [feature_identity(f) for f in doc["features"]],
            "entry": {"mode": entry["mode"], "side": entry["side"],
                      "conditions": [[c["feature"], c["op"], c["threshold_kind"]]
                                     for c in entry.get("conditions") or []],
                      "forecast": (entry.get("forecast") or {}).get("feature"),
                      "tokens": sorted(entry.get("tokens") or [])},
            **({"exit_features": [doc["exit"].get(k) for k in ("take_profit_feature", "stop_loss_feature")]}
               if any(doc["exit"].get(k) for k in ("take_profit_feature", "stop_loss_feature")) else {})}


def normalize_spec(raw):
    """Validate ``raw`` (closed key sets, bounded values), fill defaults,
    return a :class:`StrategySpec`. Raises :class:`SpecError`."""
    _closed(raw, ("schema", "name", "source", "data", "features", "entry", "exit", "sizing",
                  "abstain", "horizon_bars", "cost_model", "search"), "spec")
    if raw.get("schema", SPEC_SCHEMA) != SPEC_SCHEMA:
        raise SpecError("SCHEMA", repr(raw.get("schema")))
    name = raw.get("name", "strategy")
    if type(name) is not str or not _ID.match(name):
        raise SpecError("BAD_NAME")
    source = _closed(raw.get("source", {"kind": "strategy-spec-v1", "ref": name}), ("kind", "ref"), "source")
    if source.get("kind") not in SOURCE_KINDS:
        raise SpecError("BAD_SOURCE_KIND", str(source.get("kind"))[:40])
    ref = source.get("ref", "")
    if type(ref) is not str or len(ref) > 200:
        raise SpecError("BAD_SOURCE_REF")
    data = _closed(raw.get("data"), ("timeframe", "symbols", "peer_symbol", "requires"), "data")
    tf = data.get("timeframe")
    if tf not in TIMEFRAMES:
        raise SpecError("BAD_TIMEFRAME", str(tf)[:20])
    symbols = data.get("symbols", [])
    if (type(symbols) is not list or len(symbols) > MAX_SYMBOLS
            or any(type(s) is not str or not _SYMBOL.match(s) for s in symbols) or len(set(symbols)) != len(symbols)):
        raise SpecError("BAD_SYMBOLS")
    peer = data.get("peer_symbol")
    if peer is not None and (type(peer) is not str or not _SYMBOL.match(peer)):
        raise SpecError("BAD_PEER")
    requires = _closed(data.get("requires", {}), ("candles", "book", "trades", "funding") + OPTIONAL_REQUIRES,
                       "requires")
    for k, v in requires.items():
        if type(v) is not bool:
            raise SpecError("BAD_REQUIRES", k)
    raw_requires = requires
    requires = {"candles": True, "book": requires.get("book", False), "trades": requires.get("trades", False),
                "funding": requires.get("funding", False)}
    requires.update({k: True for k in OPTIONAL_REQUIRES if raw_requires.get(k)})
    features = raw.get("features", [])
    if type(features) is not list or len(features) > MAX_FEATURES:
        raise SpecError("BAD_FEATURES")
    catalog = method_catalog()
    feats, ids = [], set()
    for f in features:
        if type(f) is dict and "chain" in f:
            # ``chain_id`` is derived; a normalized document may carry it (re-normalization
            # is idempotent) but it must match the chain it describes.
            f = _closed(f, ("id", "chain", "chain_id"), "feature")
        else:
            f = _closed(f, ("id", "method", "window"), "feature")
        fid = f.get("id")
        if type(fid) is not str or not _FEATURE_ID.match(fid) or fid in ids:
            raise SpecError("BAD_FEATURE_ID", str(fid)[:20])
        if "chain" in f:
            ids.add(fid)
            cf = chain_feature(fid, f["chain"], peer is not None, requires)
            if "chain_id" in f and f["chain_id"] != cf["chain_id"]:
                raise SpecError("CHAIN_ID_MISMATCH", fid)
            feats.append(cf)
            continue
        if f.get("method") not in catalog:
            raise SpecError("UNKNOWN_METHOD", str(f.get("method"))[:40])
        if needs_peer(f["method"]) and peer is None:
            raise SpecError("METHOD_NEEDS_PEER", f["method"])
        window = _num(f.get("window", 32), "BAD_WINDOW", 8, 64, integer=True)
        ids.add(fid)
        feats.append({"id": fid, "method": f["method"], "window": window})
    entry = _closed(raw.get("entry"), ("mode", "side", "conditions", "forecast", "tokens"), "entry")
    mode = entry.get("mode")
    if mode not in ENTRY_MODES:
        raise SpecError("BAD_ENTRY_MODE", str(mode)[:20])
    side = entry.get("side", "both" if mode == "linear_forecast" else "long")
    if side not in SIDES:
        raise SpecError("BAD_SIDE")
    out_entry = {"mode": mode, "side": side, "conditions": [], "forecast": None, "tokens": []}
    if mode == "threshold":
        if side == "both":
            raise SpecError("BAD_SIDE", "threshold entries need side long or short")
        conditions = entry.get("conditions")
        if type(conditions) is not list or not 1 <= len(conditions) <= MAX_CONDITIONS:
            raise SpecError("BAD_CONDITIONS")
        for c in conditions:
            c = _closed(c, ("feature", "op", "threshold", "threshold_kind"), "condition")
            if c.get("feature") not in ids:
                raise SpecError("UNKNOWN_FEATURE", str(c.get("feature"))[:20])
            if c.get("op") not in OPS:
                raise SpecError("BAD_OP")
            kind = c.get("threshold_kind", "value")
            if kind not in THRESHOLD_KINDS:
                raise SpecError("BAD_THRESHOLD_KIND")
            lo, hi = (0.0, 1.0) if kind == "train_quantile" else (-1e9, 1e9)
            out_entry["conditions"].append({"feature": c["feature"], "op": c["op"], "threshold_kind": kind,
                                            "threshold": _num(c.get("threshold"), "BAD_THRESHOLD", lo, hi)})
    elif mode == "linear_forecast":
        fc = _closed(entry.get("forecast"), ("feature", "min_edge_bps"), "forecast")
        if fc.get("feature") not in ids:
            raise SpecError("UNKNOWN_FEATURE", str(fc.get("feature"))[:20])
        out_entry["forecast"] = {"feature": fc["feature"],
                                 "min_edge_bps": _num(fc.get("min_edge_bps", 0.0), "BAD_MIN_EDGE", 0, 1000)}
    else:
        tokens = entry.get("tokens")
        if (type(tokens) is not list or not 1 <= len(tokens) <= 8
                or any(type(t) is not str or not _TOKEN.match(t) for t in tokens)):
            raise SpecError("BAD_TOKENS")
        if side == "both":
            raise SpecError("BAD_SIDE", "event entries need side long or short")
        out_entry["tokens"] = sorted(set(tokens))
    if mode != "event_tokens" and not feats:
        raise SpecError("BAD_FEATURES", "feature entries need at least one feature")
    exit_ = _closed(raw.get("exit", {}), tuple(DEFAULT_EXIT) + OPTIONAL_EXIT, "exit")
    out_exit = {"take_profit_bps": _num(exit_.get("take_profit_bps"), "BAD_TP", 0.1, 10_000, optional=True),
                "stop_loss_bps": _num(exit_.get("stop_loss_bps"), "BAD_SL", 0.1, 10_000, optional=True),
                "max_holding_bars": _num(exit_.get("max_holding_bars", 1), "BAD_HOLDING", 1, 512, integer=True),
                "exit_on_signal_flip": exit_.get("exit_on_signal_flip", False)}
    if type(out_exit["exit_on_signal_flip"]) is not bool:
        raise SpecError("BAD_EXIT_FLIP")
    # Exits at levels: the take-profit / stop distance (bps from the signal
    # close) is a feature's value at the signal bar, e.g. the next level or a
    # price just behind a density. The minimum-net rule is the protocol's
    # (``exit_policy``): an entry whose level nets less is skipped.
    for key, fixed in (("take_profit_feature", "take_profit_bps"), ("stop_loss_feature", "stop_loss_bps")):
        if exit_.get(key) is not None:
            if exit_[key] not in ids:
                raise SpecError("UNKNOWN_FEATURE", str(exit_[key])[:20])
            if out_exit[fixed] is not None:
                raise SpecError("BAD_EXIT", f"{key} and {fixed} are exclusive")
            out_exit[key] = exit_[key]
    sizing = _closed(raw.get("sizing", {}), tuple(DEFAULT_SIZING), "sizing")
    sizing = dict(DEFAULT_SIZING, **sizing)
    if sizing["mode"] not in SIZING_MODES:
        raise SpecError("BAD_SIZING_MODE")
    out_sizing = {"mode": sizing["mode"], "fraction": _num(sizing["fraction"], "BAD_FRACTION", 0.001, 10),
                  "target_annual_vol": _num(sizing["target_annual_vol"], "BAD_TARGET_VOL", 0.001, 5),
                  "vol_lookback_bars": _num(sizing["vol_lookback_bars"], "BAD_VOL_LOOKBACK", 8, 2000, integer=True),
                  "max_leverage": _num(sizing["max_leverage"], "BAD_LEVERAGE", 0.01, 10),
                  "capital": _num(sizing["capital"], "BAD_CAPITAL", 1, 1e12)}
    abstain = _closed(raw.get("abstain", {}), tuple(DEFAULT_ABSTAIN), "abstain")
    skip = abstain.get("skip_regimes", [])
    if type(skip) is not list or len(skip) > 16 or any(type(s) is not str or not _TOKEN.match(s) for s in skip):
        raise SpecError("BAD_SKIP_REGIMES")
    out_abstain = {"skip_regimes": sorted(set(skip)),
                   "max_spread_bps": _num(abstain.get("max_spread_bps"), "BAD_MAX_SPREAD", 0, 10_000, optional=True),
                   "min_vol_bps": _num(abstain.get("min_vol_bps"), "BAD_MIN_VOL", 0, 100_000, optional=True),
                   "max_vol_bps": _num(abstain.get("max_vol_bps"), "BAD_MAX_VOL", 0, 100_000, optional=True)}
    horizon = _num(raw.get("horizon_bars", out_exit["max_holding_bars"]), "BAD_HORIZON", 1, 512, integer=True)
    cost = _closed(raw.get("cost_model", {}), tuple(DEFAULT_COST_MODEL), "cost_model")
    cost = dict(DEFAULT_COST_MODEL, **cost)
    if type(cost["id"]) is not str or not _ID.match(cost["id"]):
        raise SpecError("BAD_COST_ID")
    if cost["funding"] not in FUNDING_MODES or type(cost["perpetual"]) is not bool:
        raise SpecError("BAD_COST_MODEL")
    out_cost = {"id": cost["id"],
                "maker_fee_rate": _num(cost["maker_fee_rate"], "BAD_FEE", -0.001, 0.01),
                "taker_fee_rate": _num(cost["taker_fee_rate"], "BAD_FEE", 0, 0.01),
                # Bounded explicit assumptions (used only without stored data).
                "fallback_half_spread_bps": _num(cost["fallback_half_spread_bps"], "BAD_SPREAD", 0, 50),
                "fallback_slippage_bps": _num(cost["fallback_slippage_bps"], "BAD_SLIPPAGE", 0, 100),
                "latency_bars": _num(cost["latency_bars"], "BAD_LATENCY", 1, 16, integer=True),
                "funding": cost["funding"], "perpetual": cost["perpetual"],
                "assumed_funding_bps_per_8h": _num(cost["assumed_funding_bps_per_8h"], "BAD_FUNDING", 0, 100),
                "max_book_participation": _num(cost["max_book_participation"], "BAD_PARTICIPATION", 0.001, 1,
                                               optional=True)}
    search = raw.get("search", [])
    if type(search) is not list or len(search) > MAX_SEARCH_DIMS:
        raise SpecError("BAD_SEARCH")
    out_search, paths, size = [], set(), 1
    for dim in search:
        dim = _closed(dim, ("path", "values"), "search")
        path, values = dim.get("path"), dim.get("values")
        if type(path) is not str or not _SEARCH_PATH.match(path) or path in paths:
            raise SpecError("BAD_SEARCH_PATH", str(path)[:60])
        if type(values) is not list or not 1 <= len(values) <= 16:
            raise SpecError("BAD_SEARCH_VALUES", path)
        integer = path == "exit.max_holding_bars"
        lo = 1 if integer else (-1e9 if ".conditions." in path else 0)
        values = [_num(v, "BAD_SEARCH_VALUES", lo, 1e9, integer=integer) for v in values]
        if len(set(values)) != len(values):
            raise SpecError("BAD_SEARCH_VALUES", "duplicates")
        paths.add(path)
        size *= len(values)
        out_search.append({"path": path, "values": values})
    if size > MAX_SEARCH_CANDIDATES:
        raise SpecError("SEARCH_TOO_LARGE", f"{size} > {MAX_SEARCH_CANDIDATES}")
    doc = {"schema": SPEC_SCHEMA, "name": name, "source": {"kind": source["kind"], "ref": ref},
           "data": {"timeframe": tf, "symbols": list(symbols), "peer_symbol": peer, "requires": requires},
           "features": feats, "entry": out_entry, "exit": out_exit, "sizing": out_sizing,
           "abstain": out_abstain, "horizon_bars": horizon, "cost_model": out_cost, "search": out_search}
    for candidate in search_candidates(doc):
        apply_params(doc, candidate)  # every candidate path must resolve
    return StrategySpec(canonical_bytes(doc))


def search_candidates(doc):
    """Every parameter override of the search grid (cartesian product, canonical order)."""
    dims = doc.get("search") or []
    if not dims:
        return [{}]
    return [dict(zip([d["path"] for d in dims], combo)) for combo in itertools.product(*[d["values"] for d in dims])]


def apply_params(doc, params):
    """A deep copy of ``doc`` with search ``params`` applied (paths validated)."""
    out = copy.deepcopy(doc)
    for path, value in params.items():
        parts = path.split(".")
        if parts[0] == "entry" and parts[1] == "conditions":
            idx = int(parts[2])
            if idx >= len(out["entry"]["conditions"]):
                raise SpecError("BAD_SEARCH_PATH", path)
            cond = out["entry"]["conditions"][idx]
            if cond["threshold_kind"] == "train_quantile" and not 0 <= value <= 1:
                raise SpecError("BAD_SEARCH_VALUES", path)
            cond["threshold"] = float(value)
        elif parts[:2] == ["entry", "forecast"]:
            if out["entry"]["forecast"] is None:
                raise SpecError("BAD_SEARCH_PATH", path)
            out["entry"]["forecast"]["min_edge_bps"] = float(value)
        elif parts[0] == "exit":
            if parts[1] == "max_holding_bars":
                if not 1 <= int(value) <= 512:
                    raise SpecError("BAD_SEARCH_VALUES", path)
                out["exit"]["max_holding_bars"] = int(value)
            else:
                out["exit"][parts[1]] = float(value) if value > 0 else None
        else:
            raise SpecError("BAD_SEARCH_PATH", path)
    return out


# ------------------------------------------------------------------ converters

_SERIES_STEPS = {60_000: "1m", 180_000: "3m", 300_000: "5m", 900_000: "15m", 3_600_000: "1h"}


def _definition(definition):
    if isinstance(definition, str):
        definition = json.loads(definition)
    if type(definition) is not dict:
        raise SpecError("BAD_DEFINITION")
    return definition


def from_series_composition(definition, *, symbols=(), peer_symbol=None, cost_model=None):
    """Grid ``series-composition-v1`` hypothesis definition -> StrategySpec.

    The screen (``series_composition.compose``) selected ONE feature and mapped
    it to a next-bar forecast by a linear regression on training data. The
    strategy keeps that mapping (re-fitted strictly before each evaluated
    fold), trades the forecast sign when its magnitude exceeds a minimum edge
    (searched on training data only) and holds for one bar.
    """
    d = _definition(definition)
    params = d.get("parameters") or {}
    method = params.get("method") or d.get("pattern")
    tf = params.get("timeframe") or _SERIES_STEPS.get(int(d.get("horizon_ms") or 0))
    window = params.get("window", 32)
    if needs_peer(str(method)) and peer_symbol is None:
        raise SpecError("METHOD_NEEDS_PEER", str(method))
    raw = {"name": f"series.{method}.{tf}.w{window}"[:64],
           "source": {"kind": "series-composition-v1", "ref": f"{method}|{tf}|{window}"},
           "data": {"timeframe": tf, "symbols": list(symbols), "peer_symbol": peer_symbol,
                    "requires": {"funding": True}},
           "features": [{"id": "f0", "method": method, "window": window}],
           "entry": {"mode": "linear_forecast", "side": "both", "forecast": {"feature": "f0", "min_edge_bps": 0.0}},
           "exit": {"max_holding_bars": 1}, "horizon_bars": 1,
           "search": [{"path": "entry.forecast.min_edge_bps", "values": [0.0, 2.0, 5.0, 10.0]}]}
    if cost_model:
        raw["cost_model"] = cost_model
    return normalize_spec(raw)


def from_combinatorial(definition, *, timeframe="1m", symbols=(), cost_model=None):
    """Grid ``combinatorial-v1`` (consensus-event tokens) -> StrategySpec.

    The entry is an event with ALL tokens; the side and the holding horizon
    come from the hypothesis. Events are supplied by the caller as
    ``events: [{"t": ms, "tokens": [...]}]`` per symbol.
    """
    d = _definition(definition)
    params = d.get("parameters") or {}
    tokens = [str(t) for t in params.get("tokens") or ()]
    step = TIMEFRAMES[timeframe]
    holding = max(1, min(512, int(math.ceil(int(d.get("horizon_ms") or step) / step))))
    raw = {"name": f"comb.{d.get('pattern', 'tokens')}"[:64].lower().replace(" ", "_"),
           "source": {"kind": "combinatorial-v1", "ref": "|".join(sorted(tokens))[:200]},
           "data": {"timeframe": timeframe, "symbols": list(symbols), "requires": {"funding": True}},
           "features": [], "entry": {"mode": "event_tokens", "side": "long" if int(d.get("direction", 1)) >= 0 else "short",
                                     "tokens": tokens},
           "exit": {"max_holding_bars": holding}, "horizon_bars": holding}
    if not _ID.match(raw["name"]):
        raw["name"] = "comb.tokens"
    if cost_model:
        raw["cost_model"] = cost_model
    return normalize_spec(raw)


def from_geometry_dsl(hypothesis, *, symbols=(), peer_symbol=None, cost_model=None):
    """Research-lab DSL hypothesis (``math.geometry.hypothesis.v1``) -> StrategySpec.

    ``kind=method`` clauses become threshold conditions (``value`` or
    ``train_quantile``). ``region_distance`` clauses depend on regions chosen
    in the 3D view and have no reproducible definition over long history: they
    are refused (``UNSUPPORTED_CLAUSE``).
    """
    h = _definition(hypothesis)
    feats, conds = [], []
    for i, c in enumerate(h.get("when") or []):
        if c.get("kind") != "method":
            raise SpecError("UNSUPPORTED_CLAUSE", str(c.get("kind")))
        fid = f"f{i}"
        feats.append({"id": fid, "method": c.get("method"), "window": h.get("window", 32)})
        conds.append({"feature": fid, "op": c.get("op"), "threshold": c.get("threshold"),
                      "threshold_kind": c.get("threshold_kind", "value")})
    raw = {"name": ("dsl." + str(h.get("id", "h")))[:64],
           "source": {"kind": "geometry-dsl-v1", "ref": str(h.get("id", ""))[:200]},
           "data": {"timeframe": h.get("timeframe"), "symbols": list(symbols), "peer_symbol": peer_symbol,
                    "requires": {"funding": True}},
           "features": feats, "entry": {"mode": "threshold", "side": h.get("direction"), "conditions": conds},
           "exit": {"max_holding_bars": h.get("horizon_bars", 1)}, "horizon_bars": h.get("horizon_bars", 1)}
    if cost_model:
        raw["cost_model"] = cost_model
    return normalize_spec(raw)


def from_hypothesis(method, definition, **kw):
    """Converter dispatch by Grid hypothesis method."""
    if method == "series-composition-v1":
        return from_series_composition(definition, **kw)
    if method == "combinatorial-v1":
        return from_combinatorial(definition, **kw)
    if method == "strategy-spec-v1":
        d = _definition(definition)
        spec = (d.get("parameters") or {}).get("spec", d.get("spec", d))
        return normalize_spec(spec)
    if method == "geometry-dsl-v1":
        return from_geometry_dsl(definition, **kw)
    raise SpecError("UNKNOWN_HYPOTHESIS_METHOD", str(method)[:40])


def describe(spec):
    """Compact public description (identity + structure), for listings."""
    doc = spec.document() if isinstance(spec, StrategySpec) else spec
    s = spec if isinstance(spec, StrategySpec) else normalize_spec(spec)
    return {"spec_sha256": s.spec_sha256, "lineage_sha256": s.lineage_sha256, "name": doc["name"],
            "source": doc["source"], "timeframe": doc["data"]["timeframe"],
            "features": [feature_label(f) for f in doc["features"]], "entry_mode": doc["entry"]["mode"],
            "side": doc["entry"]["side"], "horizon_bars": doc["horizon_bars"],
            "cost_model": doc["cost_model"]["id"]}
