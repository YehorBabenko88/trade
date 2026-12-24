"""Grid compute job ``math.experiment.v1``: one experiment-protocol evaluation.

Same process boundary and envelope as ``math.backtest.v1`` (see
``math_backtest.contract``)::

    python -m math_backtest run-experiment --request R --history-dir D --result OUT

Request (``math.experiment.job.v1``, closed key set)::

    {"schema": "math.experiment.job.v1", "job_id": str, "spec": {StrategySpec},
     "symbols": [str, ...],            # history documents to read (incl. a peer)
     "evaluate": [str, ...],           # symbols the strategy trades (subset)
     "start_ms": int, "end_ms": int,   # the 1m history window (inclusive)
     "timeframe": str,                 # = spec.data.timeframe
     "protocol": {...},                # experiment_protocol protocol options
     "prior_attempts": int,
     "regimes": {SYMBOL: [{t, label}]}}   # optional causal regime labels

A campaign job sets ``protocol.fold_index`` (one walk-forward fold) and never
reveals the holdout. Result envelope (``math.experiment.job.result.v1``): the
``math.backtest.result.v1`` keys, with the protocol output in ``metrics``.
"""
from __future__ import annotations

import re

from ..contract import MATH_VERSION, canonical_json, sha256_hex
from ..market_store import TIMEFRAME_MS
from .experiment_protocol import REQUEST_SCHEMA, ProtocolError, run_protocol

JOB_SCHEMA = "math.experiment.job.v1"
JOB_RESULT_SCHEMA = "math.experiment.job.result.v1"
_KEYS = frozenset(("schema", "job_id", "spec", "symbols", "evaluate", "start_ms", "end_ms", "timeframe",
                   "protocol", "prior_attempts"))
_JOB_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_SYMBOL = re.compile(r"[A-Za-z0-9]{1,64}")


def _request_sha(request):
    try:
        return sha256_hex(canonical_json(request))
    except (TypeError, ValueError):
        return sha256_hex(b"")


def envelope(request, status, error, metrics=None, history_sha256=None, trades=0):
    job_id = request.get("job_id") if type(request) is dict and type(request.get("job_id")) is str else ""
    return {"schema": JOB_RESULT_SCHEMA, "job_id": job_id, "status": status, "error": error,
            "request_sha256": _request_sha(request), "history_sha256": dict(history_sha256 or {}),
            "metrics": metrics or {}, "trades": int(trades), "math_version": MATH_VERSION,
            "execution_authority": False, "trading_authorized": False}


def validate_job(request):
    """Raise ProtocolError for a malformed job request."""
    if (type(request) is not dict or set(request) - {"regimes"} != _KEYS or request.get("schema") != JOB_SCHEMA
            or type(request.get("regimes", {})) is not dict):
        raise ProtocolError("INVALID_REQUEST", "keys or schema")
    if type(request["job_id"]) is not str or not _JOB_ID.fullmatch(request["job_id"]):
        raise ProtocolError("INVALID_REQUEST", "job_id")
    symbols, evaluate = request["symbols"], request["evaluate"]
    if (type(symbols) is not list or not 1 <= len(symbols) <= 17 or len(set(symbols)) != len(symbols)
            or any(type(s) is not str or not _SYMBOL.fullmatch(s) for s in symbols)):
        raise ProtocolError("INVALID_REQUEST", "symbols")
    if type(evaluate) is not list or not evaluate or any(s not in symbols for s in evaluate):
        raise ProtocolError("INVALID_REQUEST", "evaluate")
    tf = request["timeframe"]
    if tf not in TIMEFRAME_MS or type(request["spec"]) is not dict or (request["spec"].get("data") or {}).get("timeframe") != tf:
        raise ProtocolError("INVALID_REQUEST", "timeframe")
    for key in ("start_ms", "end_ms", "prior_attempts"):
        if type(request[key]) is not int or request[key] < 0:
            raise ProtocolError("INVALID_REQUEST", key)
    if request["end_ms"] <= request["start_ms"] or request["start_ms"] % 60_000 or request["end_ms"] % 60_000:
        raise ProtocolError("INVALID_REQUEST", "window")
    protocol = request["protocol"]
    if type(protocol) is not dict or protocol.get("reveal_holdout"):
        raise ProtocolError("INVALID_REQUEST", "protocol")


def protocol_window(request):
    """Bar window of the 1m history window: first full bar .. last full bar."""
    step = TIMEFRAME_MS[request["timeframe"]]
    start = -(-request["start_ms"] // step) * step
    end = (request["end_ms"] + 60_000) // step * step - step
    return start, end


def run_experiment_job(request, histories, history_sha256=None):
    """Pure core of ``run-experiment``: ``histories`` = {symbol: decoded document};
    ``history_sha256`` = digests of the history files as read (else of the
    canonical JSON of each document)."""
    try:
        validate_job(request)
    except ProtocolError as exc:
        return envelope(request, "FAILED", exc.code)
    given = history_sha256 or {}
    hashes = {s: given.get(s) or sha256_hex(canonical_json(histories[s]))
              for s in request["symbols"] if s in histories}
    if set(hashes) != set(request["symbols"]):
        return envelope(request, "FAILED", "HISTORY_MISSING", history_sha256=hashes)
    start, end = protocol_window(request)
    if end <= start:
        return envelope(request, "FAILED", "INVALID_REQUEST", history_sha256=hashes)
    inner = {"schema": REQUEST_SCHEMA, "spec": request["spec"],
             "histories": [histories[s] for s in request["symbols"]], "symbols": request["evaluate"],
             "start_ms": start, "end_ms": end, "protocol": request["protocol"],
             "prior_attempts": request["prior_attempts"], "reveal_holdout": False}
    if request.get("regimes"):
        inner["regimes"] = request["regimes"]
    try:
        result = run_protocol(inner)
    except ProtocolError as exc:
        return envelope(request, "FAILED", exc.code[:64], history_sha256=hashes)
    trades = len((result.get("fold") or {}).get("trades") or []) if result.get("partial") else \
        int((result.get("oos") or {}).get("trades") or 0)
    return envelope(request, "COMPLETED", None, result, hashes, trades)
