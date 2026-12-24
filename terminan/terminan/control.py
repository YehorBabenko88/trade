"""Operator control MVP: the first write actions of Terminan.

Terminan forwards a strict allowlist of operator actions to Grid over HTTP.
It never executes them itself, never sees exchange keys and never returns the
Grid token to the browser.

Safety model (all checks fail closed):

* Disabled unless ``TERMINAN_CONTROL_TOKEN`` is set (at least 16 characters).
  The page sends it in ``X-Terminan-Operator-Token``; compared in constant time.
* CSRF: ``Host`` must be a loopback host with a port, ``Origin`` is required
  and must equal ``http://<Host>``, ``Sec-Fetch-Site`` (if sent) must be
  ``same-origin``, and the custom header ``X-Terminan-Control: 1`` is required
  (a cross-origin page cannot send it without a CORS preflight, which
  Terminan never grants). Body must be ``application/json``, at most 16 KiB.
* Allowlist: node ``pause|resume|restart`` (restart needs
  ``{"confirm": "restart"}``), compute-job submit and cancel. Nothing else.
* Audit: every action that passes the provenance check is appended to
  ``<state dir>/control-audit.jsonl`` *before* Grid is called (no audit, no
  action) and its outcome afterwards. Tokens and request bodies are never
  logged; job submissions are logged by SHA-256 of the canonical request.

State dir: ``TERMINAN_STATE_DIR``, else ``%LOCALAPPDATA%/Terminan``, else
``~/.terminan``.
"""
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import hmac
import json
import os
from pathlib import Path
import re
import threading
from urllib.parse import quote

from . import data
from .system import valid_id

TOKEN_ENV = "TERMINAN_CONTROL_TOKEN"
MIN_TOKEN_LENGTH = 16
TOKEN_HEADER = "X-Terminan-Operator-Token"
CSRF_HEADER = "X-Terminan-Control"
MAX_BODY_BYTES = 16 * 1024
GRID_CONTROL_MAX_BYTES = 64 * 1024
AUDIT_FILE = "control-audit.jsonl"
NODE_ACTIONS = ("pause", "resume", "restart")
FLEET_ACTIONS = ("pause", "resume")
ACTIONS = (tuple(f"node.{a}" for a in NODE_ACTIONS) + ("job.submit", "job.cancel", "policy.update")
           + tuple(f"fleet.{a}" for a in FLEET_ACTIONS))
FLEET_STATES = ("INFRA_ONLY", "START_REQUESTED", "ACTIVE", "PAUSED", "STOPPING",
                "STOPPED", "RESUMING", "DELETING")
JOB_REQUEST_SCHEMA = "math.backtest.job.v1"
_JOB_KEYS = {"schema", "strategy", "symbols", "start_ms", "end_ms", "timeframe",
             "initial_capital", "options"}
_STRATEGY_KEYS = {"id", "version", "parameters"}
_DECIMAL = re.compile(r"[0-9]{1,15}(\.[0-9]{1,8})?")
_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "[::1]")
_audit_lock = threading.Lock()


class ControlRefused(Exception):
    """A control request was refused. ``status`` and ``code`` go to the client."""

    def __init__(self, status, code):
        super().__init__(code)
        self.status = status
        self.code = code


def _token():
    return os.environ.get(TOKEN_ENV, "")


def enabled():
    return len(_token()) >= MIN_TOKEN_LENGTH


def status():
    """Public control state for ``/api/status``. Never includes the token."""
    token = _token()
    state = "ENABLED" if enabled() else ("TOKEN_TOO_SHORT" if token else "DISABLED")
    return {"control_enabled": state == "ENABLED", "control_state": state,
            "control_actions": list(ACTIONS) if state == "ENABLED" else []}


def state_dir():
    root = os.environ.get("TERMINAN_STATE_DIR")
    if root:
        return Path(root)
    base = os.environ.get("LOCALAPPDATA")
    return Path(base) / "Terminan" if base else Path.home() / ".terminan"


def audit_path():
    return state_dir() / AUDIT_FILE


def audit(entry):
    """Append one JSON line; raises ``OSError`` if it cannot be made durable."""
    path = audit_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {"ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"), **entry}
    line = (json.dumps(record, sort_keys=True, separators=(",", ":"), allow_nan=False)
            + "\n").encode("utf-8")
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    with _audit_lock:
        fd = os.open(path, flags, 0o600)
        try:
            # os.write may write only part of the line; finish it, and treat
            # zero progress as an unavailable audit log (no dispatch follows).
            view = memoryview(line)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError("audit log write made no progress")
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)


# -- request provenance -----------------------------------------------------

def _loopback_host(host):
    name, _, port = host.rpartition(":")
    return name in _LOOPBACK_HOSTS and port.isdigit() and 0 < int(port) < 65536


def check_provenance(headers):
    """CSRF / DNS-rebinding defence for control POSTs. Raises ControlRefused."""
    host = headers.get("Host", "")
    if not _loopback_host(host):
        raise ControlRefused(403, "HOST_NOT_LOOPBACK")
    if headers.get("Origin") != "http://" + host:
        raise ControlRefused(403, "ORIGIN_MISMATCH")
    if headers.get("Sec-Fetch-Site") not in (None, "same-origin"):
        raise ControlRefused(403, "CROSS_SITE_REQUEST")
    if headers.get(CSRF_HEADER) != "1":
        raise ControlRefused(403, "CSRF_HEADER_REQUIRED")


def check_token(headers):
    supplied = (headers.get(TOKEN_HEADER) or "").encode("utf-8")
    if not hmac.compare_digest(supplied, _token().encode("utf-8")):
        raise ControlRefused(401, "OPERATOR_TOKEN_INVALID")


def read_body(headers, rfile):
    if headers.get("Transfer-Encoding") or headers.get("Content-Encoding"):
        raise ControlRefused(400, "ENCODED_BODY_REFUSED")
    if (headers.get("Content-Type") or "").split(";", 1)[0].strip().lower() != "application/json":
        raise ControlRefused(415, "JSON_REQUIRED")
    length = headers.get("Content-Length", "")
    if not length.isdecimal() or not 0 < int(length) <= MAX_BODY_BYTES:
        raise ControlRefused(413, "BODY_SIZE")
    raw = rfile.read(int(length))
    if len(raw) != int(length):
        raise ControlRefused(400, "INCOMPLETE_BODY")
    return raw


def parse_json(raw):
    try:
        value = data._decode_response(raw)
    except (UnicodeError, ValueError, RecursionError):
        raise ControlRefused(400, "INVALID_JSON") from None
    if type(value) is not dict:
        raise ControlRefused(400, "JSON_OBJECT_REQUIRED")
    return value


# -- routing and validation -------------------------------------------------

def route(path):
    """Map a control path to (action, target) or raise ControlRefused(404)."""
    if path=='/api/control/runtime-policy':return 'policy.update',None
    parts = path.split("/")
    # /api/control/nodes/{id}/{action}
    if len(parts) == 6 and parts[:4] == ["", "api", "control", "nodes"]:
        if parts[5] in NODE_ACTIONS and valid_id(parts[4]):
            return "node." + parts[5], parts[4]
    elif (len(parts) == 5 and parts[:4] == ["", "api", "control", "fleet"]
          and parts[4] in FLEET_ACTIONS):
        # The whole system: every PC's downloads, live collection and Math jobs.
        return "fleet." + parts[4], None
    elif len(parts) == 4 and parts == ["", "api", "control", "jobs"]:
        return "job.submit", None
    elif (len(parts) == 6 and parts[:4] == ["", "api", "control", "jobs"]
          and parts[5] == "cancel" and valid_id(parts[4])):
        return "job.cancel", parts[4]
    raise ControlRefused(404, "UNKNOWN_CONTROL_ACTION")


def _check_ms(value):
    return type(value) is int and 0 <= value < 2**53


def validate_job_request(body):
    """Structural check of a ``math.backtest.job.v1`` request without ``job_id``.

    Terminan does not interpret strategy parameters or compute anything; Grid
    assigns the job ID and Math validates the request again.
    """
    if set(body) - _JOB_KEYS or "job_id" in body:
        raise ControlRefused(400, "JOB_REQUEST_FIELDS")
    if body.get("schema") != JOB_REQUEST_SCHEMA:
        raise ControlRefused(400, "JOB_REQUEST_SCHEMA")
    strategy = body.get("strategy")
    if (type(strategy) is not dict or set(strategy) != _STRATEGY_KEYS
            or not valid_id(strategy.get("id")) or not valid_id(strategy.get("version"))
            or type(strategy.get("parameters")) is not dict):
        raise ControlRefused(400, "JOB_REQUEST_STRATEGY")
    symbols = body.get("symbols")
    if (type(symbols) is not list or not 1 <= len(symbols) <= 256
            or len(set(map(str, symbols))) != len(symbols)
            or any(type(s) is not str or not data.SYMBOL.fullmatch(s) for s in symbols)):
        raise ControlRefused(400, "JOB_REQUEST_SYMBOLS")
    if (not _check_ms(body.get("start_ms")) or not _check_ms(body.get("end_ms"))
            or body["start_ms"] >= body["end_ms"]):
        raise ControlRefused(400, "JOB_REQUEST_RANGE")
    if body.get("timeframe") not in data.TIMEFRAMES:
        raise ControlRefused(400, "JOB_REQUEST_TIMEFRAME")
    if "initial_capital" in body:
        capital = body["initial_capital"]
        try:
            ok = (type(capital) is str and _DECIMAL.fullmatch(capital) is not None
                  and Decimal(capital) > 0)
        except InvalidOperation:
            ok = False
        if not ok:
            raise ControlRefused(400, "JOB_REQUEST_CAPITAL")
    if "options" in body and type(body["options"]) is not dict:
        raise ControlRefused(400, "JOB_REQUEST_OPTIONS")
    return body


def _grid_post(path, payload):
    # Grid's operator token (audit H1): the read token Terminan uses for its
    # views cannot pause, resume, submit or cancel anything. Without one the
    # action is refused here (T-2), never sent with the read token.
    try:
        token = data.operator_token()
    except data.OperatorTokenMissing:
        raise ControlRefused(403, data.OperatorTokenMissing.code) from None
    return data.grid_call("POST", path, payload, max_bytes=GRID_CONTROL_MAX_BYTES, token=token)


def _forward(action, target, body):
    """Call Grid; return the projected answer for the browser."""
    if action=='policy.update':
        if set(body)!={'policy','expected_version'} or type(body['policy']) is not dict or type(body['expected_version']) is not int:
            raise ControlRefused(400,'INVALID_POLICY')
        answer=_grid_post('/control/runtime-policy',body)
        if type(answer.get('version')) is not int or type(answer.get('policy')) is not dict:raise data.GridUnavailable('policy answer')
        return answer
    if action.startswith("node."):
        verb = action.split(".", 1)[1]
        if verb == "restart" and body != {"confirm": "restart"}:
            raise ControlRefused(400, "RESTART_CONFIRMATION_REQUIRED")
        if verb != "restart" and body:
            raise ControlRefused(400, "UNEXPECTED_FIELDS")
        answer = _grid_post("/nodes/" + quote(target, safe="") + "/commands",
                            {"action": verb})
        command_id = answer.get("command_id")
        if type(command_id) not in (str, int) or type(answer.get("status")) is not str:
            raise data.GridUnavailable("command answer")
        return {"node_id": target, "action": verb, "command_id": str(command_id)[:128],
                "status": answer["status"][:64]}
    if action.startswith("fleet."):
        if body:
            raise ControlRefused(400, "UNEXPECTED_FIELDS")
        verb = action.split(".", 1)[1]
        answer = _grid_post("/fleet/" + verb, {"by": "terminan"})
        if answer.get("state") not in FLEET_STATES:
            raise data.GridUnavailable("fleet answer")
        return {"action": verb, "fleet_state": answer["state"]}
    if action == "job.submit":
        answer = _grid_post("/compute/jobs", body)
    else:
        if body:
            raise ControlRefused(400, "UNEXPECTED_FIELDS")
        answer = _grid_post("/compute/jobs/" + quote(target, safe="") + "/cancel", {})
    job_id = answer.get("job_id")
    if not valid_id(job_id) or type(answer.get("status")) is not str or (
            target is not None and job_id != target):
        raise data.GridUnavailable("job answer")
    return {"job_id": job_id, "status": answer["status"][:64]}


def handle(path, headers, rfile, client):
    """Run one control POST. Returns (http_status, json_body)."""
    if not enabled():
        return 403, {"error": "CONTROL_DISABLED"}
    try:
        check_provenance(headers)
    except ControlRefused as exc:
        # Not audited: a foreign page must not be able to grow the audit log.
        return exc.status, {"error": exc.code}
    entry = {"client": str(client)[:64], "path": path[:256]}
    try:
        action, target = route(path)
        entry.update(action=action, target=target)
        check_token(headers)
        body = parse_json(read_body(headers, rfile))
        if action == "job.submit":
            validate_job_request(body)
            entry["request_sha256"] = sha256(json.dumps(
                body, sort_keys=True, separators=(",", ":"),
                allow_nan=False).encode("utf-8")).hexdigest()
    except ControlRefused as exc:
        return _refused(entry, exc.status, exc.code)
    try:
        audit({**entry, "event": "REQUESTED"})
    except OSError:
        return 503, {"error": "AUDIT_LOG_UNAVAILABLE"}
    try:
        result = _forward(action, target, body)
    except ControlRefused as exc:
        return _refused(entry, exc.status, exc.code)
    except data.GridRefused as exc:
        status_code, outcome = (404 if exc.status == 404 else 409), {"error": "GRID_REFUSED"}
        _audit_quietly({**entry, "event": "GRID_REFUSED", "grid_status": exc.status})
        return status_code, outcome
    except data.GridUnavailable:
        _audit_quietly({**entry, "event": "GRID_UNAVAILABLE"})
        return 503, {"error": "Grid unavailable"}
    _audit_quietly({**entry, "event": "ACCEPTED", "result": result})
    return 200, result


def _refused(entry, status_code, code):
    _audit_quietly({**entry, "event": "REFUSED", "reason": code})
    return status_code, {"error": code}


def _audit_quietly(entry):
    try:
        audit(entry)
    except OSError:
        pass  # The REQUESTED line is already durable; the outcome is best effort.
