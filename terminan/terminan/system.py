"""Read-only system views: Grid coordinator state and Grid compute jobs.

Terminan only passes Grid's answers through, after strict validation and
projection onto known fields. It computes no market math (Math does) and
collects no market data (Grid does). Every view returns an envelope::

    {"source": "<grid route>", "state": "OK" | "NOT_CONFIGURED" | "UNAVAILABLE", "data": ...}

``NOT_CONFIGURED`` means ``TERMINAN_GRID_URL`` is unset (no network is
attempted); ``UNAVAILABLE`` means Grid failed, refused or answered outside the
contract. Errors, URLs and the Grid token are never included.

Compute-job routes follow the r73 cross-module contract (Grid
``/compute/jobs``; results ``math.backtest.result.v1`` produced by Math).
"""
import json
import math
import re
from urllib.parse import quote

from . import data

ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
VIEW_MAX_BYTES = 1024 * 1024
MAX_TEXT = 500
MAX_JOBS = 200
MAX_METRICS = 200
MAX_DETAILS_BYTES = 16 * 1024
RESULT_SCHEMA = "math.backtest.result.v1"
REQUEST_SCHEMA = "math.backtest.job.v1"
_SECRET_KEY = re.compile(r"token|secret|passw|credential|private|key", re.IGNORECASE)


class ContractError(data.GridUnavailable):
    """Grid answered, but outside the expected shape."""


class NotFound(Exception):
    """Grid says the requested object does not exist (HTTP 404)."""


def valid_id(value):
    return type(value) is str and ID.fullmatch(value) is not None


def _text(value, *, required=False):
    if value is None and not required:
        return None
    if type(value) is not str:
        raise ContractError("text expected")
    return value[:MAX_TEXT]


def _opt_int(value):
    if value is None:
        return None
    if type(value) is not int:
        raise ContractError("integer expected")
    return value


def _scalar(value):
    if value is None or type(value) in (bool, int, float):
        return value
    if type(value) is str:
        return value[:MAX_TEXT]
    raise ContractError("scalar expected")


def _timestamp(value):
    """Grid sends timestamps as ISO text or epoch numbers; keep either."""
    if value is None or type(value) in (int, float):
        return value
    if type(value) is str:
        return value[:64]
    raise ContractError("timestamp expected")


def _view(source, reader):
    envelope = {"source": source}
    try:
        if data.grid_endpoint() is None:
            return {**envelope, "state": "NOT_CONFIGURED", "data": None}
        return {**envelope, "state": "OK", "data": reader()}
    except data.GridRefused as exc:
        if exc.status == 404:
            raise NotFound() from None
        return {**envelope, "state": "UNAVAILABLE", "data": None}
    except (data.GridUnavailable, KeyError, TypeError, ValueError):
        return {**envelope, "state": "UNAVAILABLE", "data": None}


def _get(path, **params):
    return data.grid_call("GET", path, max_bytes=VIEW_MAX_BYTES, **params)


# -- Grid coordinator state -------------------------------------------------

def health():
    def read():
        body = _get("/health")
        if type(body.get("ok")) is not bool:
            raise ContractError("health.ok")
        return {"ok": body["ok"], "service": _text(body.get("service")),
                "runtime_state": _text(body.get("runtime_state"))}
    return _view("grid:/health", read)


def _public_scalars(row):
    """Scalar fields of a node heartbeat, without anything that looks secret."""
    return {str(k)[:64]: _scalar(v) for k, v in row.items()
            if type(k) is str and not _SECRET_KEY.search(k)
            and (v is None or type(v) in (bool, int, float, str))}


def grid_status():
    def read():
        body = _get("/status")
        nodes, assignments = body.get("nodes"), body.get("assignments")
        count = body.get("instrument_count")
        if type(nodes) is not dict or type(assignments) is not dict or type(count) is not int:
            raise ContractError("status shape")
        out_nodes = {}
        for node_id, row in list(nodes.items())[:1000]:
            if not valid_id(node_id) or type(row) is not dict:
                raise ContractError("status node")
            out_nodes[node_id] = _public_scalars(row)
        out_assignments = {}
        for node_id, symbols in list(assignments.items())[:1000]:
            if (not valid_id(node_id) or type(symbols) is not list
                    or any(type(s) is not str or not data.SYMBOL.fullmatch(s) for s in symbols)):
                raise ContractError("status assignment")
            out_assignments[node_id] = symbols
        return {"nodes": out_nodes, "assignments": out_assignments, "instrument_count": count}
    return _view("grid:/status", read)


_CLUSTER_TOTALS = ("nodes_total", "nodes_online", "cpu_count", "cpu_pct", "ram_total_bytes",
                   "ram_used_bytes", "ram_pct", "disk_total_bytes", "disk_free_bytes",
                   "local_data_bytes", "assigned_symbols", "instrument_count")
_QUEUES = ("compute_jobs", "archive_days", "ohlcv_backfill", "compute_by_node")
_ARCHIVE_PROGRESS = {
    "trade_archive_progress": ("planned", "saved", "running", "retry", "failed"),
    "orderbook_progress": ("planned", "saved", "running", "unavailable", "failed", "zip_bytes"),
}


def _number(value):
    if value is None or (type(value) in (int, float) and math.isfinite(value)):
        return value
    raise ContractError("number expected")


def _counts(value):
    if value is None:
        return None
    if type(value) is not dict or len(value) > 1000:
        raise ContractError("counts")
    out = {}
    for key, count in value.items():
        if type(key) is not str or type(count) is not int:
            raise ContractError("count")
        out[key[:128]] = count
    return out


def _archive_progress(rows, fields):
    if rows is None:
        return None
    if type(rows) is not list or len(rows) > 1000:
        raise ContractError("archive progress")
    out = []
    for row in rows:
        if type(row) is not dict or type(row.get("symbol")) is not str or not data.SYMBOL.fullmatch(row["symbol"]):
            raise ContractError("archive progress symbol")
        counts = {field: row.get(field) for field in fields}
        if any(type(n) is not int or n < 0 for n in counts.values()):
            raise ContractError("archive progress count")
        out.append({"symbol": row["symbol"], **counts})
    return out


_FLEET_STATES = ("INFRA_ONLY", "START_REQUESTED", "ACTIVE", "PAUSED", "STOPPING",
                 "STOPPED", "RESUMING", "DELETING")


def cluster():
    """Whole-cluster diagnostics from Grid's ``/cluster/summary``: PCs online,
    cores, RAM, disk, load, each PC's capacity share, database size, queues."""
    def read():
        body = _get("/cluster/summary")
        nodes = body.get("nodes")
        if type(nodes) is not list or len(nodes) > 1000:
            raise ContractError("cluster nodes")
        out = {k: _number(body.get(k)) for k in _CLUSTER_TOTALS}
        state = body.get("runtime_state")
        out["runtime_state"] = state if state in _FLEET_STATES else None
        out["nodes"] = []
        for row in nodes:
            if type(row) is not dict or not valid_id(row.get("node_id")):
                raise ContractError("cluster node")
            out["nodes"].append(_public_scalars(row))
        queues = body.get("queues")
        if queues is None:
            out["queues"] = None
        elif type(queues) is dict:
            out["queues"] = {k: _counts(queues.get(k)) for k in _QUEUES}
            out["queues"].update({k: _archive_progress(queues.get(k), fields) for k, fields in _ARCHIVE_PROGRESS.items()})
            out["queues"]["database_bytes"] = _number(queues.get("database_bytes"))
        else:
            raise ContractError("cluster queues")
        return out
    return _view("grid:/cluster/summary", read)


def lifecycle():
    def read():
        body = _get("/lifecycle")
        phase, completed = body.get("phase"), body.get("completed")
        details, capabilities = body.get("details", {}), body.get("capabilities", {})
        if (type(phase) is not str or type(completed) is not list
                or any(type(p) is not str for p in completed)
                or type(details) is not dict or type(capabilities) is not dict
                or any(type(k) is not str or type(v) is not bool
                       for k, v in capabilities.items())):
            raise ContractError("lifecycle shape")
        encoded = json.dumps(details, allow_nan=False, default=str)
        return {"phase": phase[:64], "completed": [p[:64] for p in completed[:64]],
                "details": details if len(encoded) <= MAX_DETAILS_BYTES else {"truncated": True},
                "capabilities": capabilities, "updated_at": _timestamp(body.get("updated_at"))}
    return _view("grid:/lifecycle", read)


_UPDATE_KEYS = ("state", "version", "current", "previous", "pending", "running",
                "updated_at", "started_at", "finished_at", "error", "detail")


def update_status():
    def read():
        body = _get("/control/update/status")
        if type(body.get("running")) is not bool:
            raise ContractError("update.running")
        return {key: _scalar(body.get(key)) for key in _UPDATE_KEYS}
    return _view("grid:/control/update/status", read)


# -- Grid compute jobs (r73 contract) --------------------------------------

_JOB_TEXT = ("status", "job_type", "type", "node_id", "error")
_JOB_TIMES = ("created_at", "updated_at", "started_at", "finished_at")


def _request_summary(request):
    if request is None:
        return None
    if type(request) is not dict:
        raise ContractError("job request")
    strategy = request.get("strategy")
    symbols = request.get("symbols")
    return {
        "strategy_id": _text(strategy.get("id")) if type(strategy) is dict else None,
        "strategy_version": _text(strategy.get("version")) if type(strategy) is dict else None,
        "symbols": [s for s in symbols[:100] if type(s) is str and data.SYMBOL.fullmatch(s)]
        if type(symbols) is list else None,
        "timeframe": _text(request.get("timeframe")),
        "start_ms": _opt_int(request.get("start_ms")),
        "end_ms": _opt_int(request.get("end_ms")),
    }


def _job(row):
    if type(row) is not dict or not valid_id(row.get("job_id")):
        raise ContractError("job row")
    if type(row.get("status")) is not str:
        raise ContractError("job status")
    job = {"job_id": row["job_id"]}
    job.update({key: _text(row.get(key)) for key in _JOB_TEXT})
    job.update({key: _timestamp(row.get(key)) for key in _JOB_TIMES})
    job["attempts"] = _opt_int(row.get("attempts"))
    job["request"] = _request_summary(row.get("request"))
    # Grid's availability flag decides whether the UI offers the result; only a
    # real boolean is accepted (missing/other -> None, never coerced to True).
    available = row.get("result_available")
    job["result_available"] = available if type(available) is bool else None
    return job


def jobs(limit=50):
    limit = max(1, min(int(limit), MAX_JOBS))

    def read():
        rows = _get("/compute/jobs", limit=limit).get("jobs")
        if type(rows) is not list:
            raise ContractError("jobs list")
        return [_job(row) for row in rows[:MAX_JOBS]]
    return _view("grid:/compute/jobs", read)


def job(job_id):
    if not valid_id(job_id):
        raise ValueError("invalid job id")

    def read():
        body = _get("/compute/jobs/" + quote(job_id, safe=""))
        if body.get("job_id") != job_id:
            raise ContractError("job id mismatch")
        return _job(body)
    return _view("grid:/compute/jobs/{job_id}", read)


_METRIC_DECIMAL = re.compile(r"-?[0-9]+(?:\.[0-9]+)?")
_METRIC_DIGEST = re.compile(r"[0-9a-f]{64}")
_VARIANT_COUNTS = ("trades", "wins", "losses")
_VARIANT_MONEY = ("gross_pnl", "fees", "net_pnl", "return_on_capital")


def _metric_count(value):
    if type(value) is not int or not 0 <= value <= 2**53 - 1:
        raise ContractError("metric count")
    return value


def _metric_digest(value):
    if type(value) is not str or not _METRIC_DIGEST.fullmatch(value):
        raise ContractError("metric digest")
    return value


def _per_symbol_metrics(value):
    """Project Math's existing v1 result; never compute or coerce money."""
    if type(value) is not dict or len(value) > 100:
        raise ContractError("per_symbol metrics")
    out = {}
    remaining = MAX_METRICS
    for symbol, row in value.items():
        if (type(symbol) is not str or not data.SYMBOL.fullmatch(symbol)
                or type(row) is not dict):
            raise ContractError("symbol metrics")
        entry = {key: _metric_digest(row.get(key))
                 for key in ("strategy_fingerprint", "output_sha256")}
        if "candles_processed" in row:
            entry["candles_processed"] = _metric_count(row["candles_processed"])
        if "variants" in row:
            variants = row["variants"]
            if type(variants) is not dict or len(variants) > remaining:
                raise ContractError("variant metrics")
            remaining -= len(variants)
            entry["variants"] = {}
            for name, metrics in variants.items():
                if (type(name) is not str or not 1 <= len(name) <= 128
                        or type(metrics) is not dict):
                    raise ContractError("variant metrics")
                projected = {key: _metric_count(metrics.get(key))
                             for key in _VARIANT_COUNTS}
                for key in _VARIANT_MONEY:
                    if key == "return_on_capital" and key not in metrics:
                        continue
                    amount = metrics.get(key)
                    if (type(amount) is not str or len(amount) > MAX_TEXT
                            or not _METRIC_DECIMAL.fullmatch(amount)):
                        raise ContractError("decimal metric")
                    projected[key] = amount
                entry["variants"][name] = projected
        out[symbol] = entry
    return out


def _metrics(value):
    if type(value) is not dict or len(value) > MAX_METRICS:
        raise ContractError("metrics")
    out = {}
    for key, item in value.items():
        if type(key) is not str:
            raise ContractError("metric key")
        if key == "per_symbol":
            out[key] = _per_symbol_metrics(item)
        elif item is None or type(item) in (bool, int, float, str):
            if type(item) is float and not math.isfinite(item):
                raise ContractError("nonfinite metric")
            # Refuse collisions caused by legacy key truncation.
            short_key = key[:128]
            if short_key in out:
                raise ContractError("duplicate projected metric")
            out[short_key] = _scalar(item)
        # Unknown nested metric extensions remain unrendered.
    return out


def job_result(job_id):
    """Math's ``math.backtest.result.v1`` for one job, as stored by Grid.

    Accepted shapes: the result document itself, or ``{"result": <document>}``.
    A result that claims execution or trading authority is refused.
    """
    if not valid_id(job_id):
        raise ValueError("invalid job id")

    def read():
        body = _get("/compute/jobs/" + quote(job_id, safe="") + "/result")
        doc = body.get("result") if body.get("schema") is None else body
        if type(doc) is not dict or doc.get("schema") != RESULT_SCHEMA:
            raise ContractError("result schema")
        if doc.get("job_id") != job_id or doc.get("status") not in ("COMPLETED", "FAILED"):
            raise ContractError("result identity")
        if doc.get("execution_authority") is not False or doc.get("trading_authorized") is not False:
            raise ContractError("result authority")
        history = doc.get("history_sha256", {})
        if type(history) is not dict or any(
                type(k) is not str or type(v) is not str for k, v in history.items()):
            raise ContractError("history digests")
        trades = doc.get("trades")
        if trades is not None and (type(trades) is not int or trades < 0):
            raise ContractError("trades")
        return {"schema": RESULT_SCHEMA, "job_id": job_id, "status": doc["status"],
                "error": _text(doc.get("error")), "metrics": _metrics(doc.get("metrics", {})),
                "trades": trades, "math_version": _text(doc.get("math_version")),
                "request_sha256": _text(doc.get("request_sha256")),
                "history_sha256": {k[:32]: v[:64] for k, v in list(history.items())[:100]},
                "execution_authority": False, "trading_authorized": False}
    return _view("grid:/compute/jobs/{job_id}/result", read)


# -- imported Meta levels (local, read-only) --------------------------------

META_ARCHIVE_ENV = "TERMINAN_META_LEVELS_ARCHIVE"
META_SOURCE_ENV = "TERMINAN_META_LEVELS_SOURCE_ID"
META_CONNECTION_ENV = "TERMINAN_META_LEVELS_CONNECTION_ID"


def meta_levels(symbol):
    """Imported Meta ``level_map`` ownership for ``symbol``, read-only.

    Hidden (``NOT_CONFIGURED``) unless ``TERMINAN_META_LEVELS_ARCHIVE`` names an
    existing archive written by ``python -m terminan.meta_levels_import``.
    The archive stores ``signature -> metascalp_id`` only (no prices): it is
    the record of what Meta once published, not the terminal's current state.
    """
    import os
    from pathlib import Path
    data.validate(symbol)
    envelope = {"source": "terminan.meta_levels_import", "authority": "ARCHIVE_READ_ONLY",
                "symbol": symbol}
    raw_path = os.environ.get(META_ARCHIVE_ENV, "").strip()
    if not raw_path:
        return {**envelope, "state": "NOT_CONFIGURED", "data": None}
    try:
        source_id = os.environ.get(META_SOURCE_ENV, "").strip()
        connection_id = int(os.environ.get(META_CONNECTION_ENV, "").strip())
        path = Path(raw_path)
        # Never create a store from the viewer: the archive must already exist.
        if not source_id or not path.is_file() or path.is_symlink():
            raise ValueError("archive not available")
        from .meta_levels_import import MetaLevelArchive
        ownership = MetaLevelArchive(path).level_ownership(source_id, connection_id, symbol)
        levels = [{"signature": s, "metascalp_id": i} for s, i in sorted(ownership.items())]
    except Exception:  # Fail closed without leaking paths or store errors.
        return {**envelope, "state": "UNAVAILABLE", "data": None}
    return {**envelope, "state": "OK",
            "data": {"source_id": source_id, "connection_id": connection_id, "levels": levels}}
