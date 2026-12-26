"""Research lab behind the 3D view: regions, Math operations on them, the
"fantasy" loop with Claude and storage of the results in Grid.

Terminan computes nothing itself. Bars come from Grid's read API
(``/market/v1/candles``, at most 1000 closed bars per symbol and timeframe),
every computation is a Math service call (``math_client.lab``), and saved
items go to Grid's ``/research-lab`` routes: reads with the read token,
writes with the operator token (``data.operator_token``).

Claude is optional. ``POST /api/lab/ask-claude`` builds a compact analysis
request and prompt in Math; only if ``ANTHROPIC_API_KEY`` is set on this
host is that prompt sent to ``https://api.anthropic.com/v1/messages`` (model
``TERMINAN_CLAUDE_MODEL``, default ``claude-opus-5-6``) with a strict JSON
output schema. The reply is validated by Math against the hypothesis DSL;
anything that does not parse, is not the DSL or names unknown methods is
rejected with a reason. Without a key the prepared prompt is returned for
copying. The key is sent only to api.anthropic.com and never logged or
returned.

Everything here is research: nothing feeds live or paper trading,
readiness or acceptance.
"""
import json
import os
import re
import urllib.error
import urllib.request

from . import data, math_client

LAB_DEADLINE_SECONDS = 90
SERIES_BARS = 1000
TIMEFRAMES = ("1m", "5m", "15m", "1h")
MAX_SERIES = 4
CLAUDE_URL = "https://api.anthropic.com/v1/messages"
CLAUDE_API_VERSION = "2026-10-21"
CLAUDE_FALLBACK_BETA = "server-side-fallback-2026-07-01"
# Models that accept server-side refusal fallbacks ("default" routing).
CLAUDE_FALLBACK_MODELS = ("claude-opus-5-6", "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-6",
                          "claude-sonnet-5-5", "claude-fable-5-2", "claude-fable-5-1")
DEFAULT_MODEL = "claude-opus-5-6"
MODEL_ID = re.compile(r"^[a-z0-9][a-z0-9.-]{2,63}$")
CLAUDE_TIMEOUT_SECONDS = 180
CLAUDE_MAX_TOKENS = 16000
CLAUDE_MAX_RESPONSE_BYTES = 2 << 20
SYSTEM_PROMPT = ("You are a careful quantitative research assistant. You only propose testable "
                 "hypotheses in the given JSON domain-specific language; you never write code. "
                 "Most hypotheses about market series fail out of sample: prefer few, distinct, "
                 "falsifiable ideas grounded in the numbers you were given.")
ITEM_KINDS = ("region", "hypothesis", "test_result")


def claude_model():
    raw = os.environ.get("TERMINAN_CLAUDE_MODEL", "").strip() or DEFAULT_MODEL
    if not MODEL_ID.match(raw):
        raise ValueError("TERMINAN_CLAUDE_MODEL is not a model id")
    return raw


def claude_configured():
    return bool(os.environ.get("ANTHROPIC_API_KEY", "").strip())


# -- inputs -------------------------------------------------------------------
def _symbol(value, name="symbol"):
    if type(value) is not str or not data.SYMBOL.fullmatch(value):
        raise ValueError(f"invalid {name}")
    return value


def _timeframe(value):
    if value not in TIMEFRAMES:
        raise ValueError("timeframe must be one of " + ", ".join(TIMEFRAMES))
    return value


def _number(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number and abs(number) != float("inf") else None


def series(symbol, timeframe):
    """``math.geometry.lab.series.v1`` from Grid's closed candles."""
    _symbol(symbol)
    _timeframe(timeframe)
    rows = data.candles(symbol, timeframe, SERIES_BARS, poc=False)
    step = {"1m": 60_000, "5m": 300_000, "15m": 900_000, "1h": 3_600_000}[timeframe]
    bars, last = [], None
    for row in rows:
        if type(row) is not dict or row.get("complete") is not True:
            continue
        t = row.get("t")
        values = [_number(row.get(k)) for k in ("o", "h", "l", "c")]
        volume = _number(row.get("v")) or 0.0
        if (type(t) is not int or t % step or (last is not None and t <= last)
                or any(v is None or v <= 0 for v in values) or volume < 0):
            continue
        bars.append([t, *values, volume])
        last = t
    if not bars:
        raise ValueError(f"no closed {timeframe} bars for {symbol}")
    return {"schema": "math.geometry.lab.series.v1", "symbol": symbol, "timeframe": timeframe, "bars": bars}


def _series_list(wanted):
    if type(wanted) is not list or not 1 <= len(wanted) <= MAX_SERIES:
        raise ValueError(f"series: 1..{MAX_SERIES} entries")
    keys = []
    for item in wanted:
        if type(item) is not dict or set(item) != {"symbol", "timeframe"}:
            raise ValueError("series entry = {symbol, timeframe}")
        key = (_symbol(item["symbol"]), _timeframe(item["timeframe"]))
        if key not in keys:
            keys.append(key)
    return [series(s, tf) for s, tf in keys]


def _list(body, key, limit):
    value = body.get(key, [])
    if type(value) is not list or len(value) > limit:
        raise ValueError(f"{key}: at most {limit} entries")
    return value


# -- Math operations ----------------------------------------------------------------
def compose(body):
    regions = _list(body, "regions", 8)
    ops = _list(body, "ops", 8)
    wanted = body.get("series") or [{"symbol": regions[0].get("symbol") if regions and type(regions[0]) is dict
                                     else None, "timeframe": "1m"}]
    with data.guarded(LAB_DEADLINE_SECONDS):
        return math_client.lab("compose", {"regions": regions, "ops": ops, "series": _series_list(wanted)})


class LabRefused(Exception):
    """A lab action refused with a fixed code (HTTP ``status``)."""

    def __init__(self, status, code):
        super().__init__(code)
        self.status, self.code = status, code


MAX_PRIOR_TESTS = 100_000


def _prior_tests(symbol, body=None):
    """Hypotheses already tested for this symbol (Bonferroni across sessions).

    Returns (count, source, override). When Grid's ``/research-lab/stats`` is
    unavailable the test is refused with ``PRIOR_TESTS_UNAVAILABLE`` (audit
    T-1): silently using 0 would understate the multiple-testing correction.
    The operator may instead state the count explicitly with
    ``prior_tests_override`` (an integer); the result then records it
    (``prior_tests_source: OPERATOR_OVERRIDE``, ``prior_tests_override``).
    """
    try:
        stats = data.grid_call("GET", "/research-lab/stats", symbol=symbol)
        tested = stats.get("tested_hypotheses")
        if type(tested) is int and 0 <= tested <= MAX_PRIOR_TESTS:
            return tested, "GRID_RESEARCH_LAB", None
    except data.GridUnavailable:
        pass
    override = (body or {}).get("prior_tests_override")
    if override is None:
        raise LabRefused(409, "PRIOR_TESTS_UNAVAILABLE")
    if type(override) is not int or not 0 <= override <= MAX_PRIOR_TESTS:
        raise ValueError("prior_tests_override must be an integer 0..100000")
    return override, "OPERATOR_OVERRIDE", override


def _with_prior(result, source, override):
    out = {**result, "prior_tests_source": source}
    if override is not None:
        out["prior_tests_override"] = override
    return out


def hypothesis_test(body):
    symbol = _symbol(body.get("symbol"))
    peer = body.get("peer_symbol")
    if peer is not None:
        _symbol(peer, "peer_symbol")
    hypotheses = _list(body, "hypotheses", 8)
    tfs = []
    for h in hypotheses:
        tf = h.get("timeframe") if type(h) is dict else None
        if tf in TIMEFRAMES and tf not in tfs:
            tfs.append(tf)
    if not tfs:
        raise ValueError("no hypothesis with a known timeframe")
    if len(tfs) * (2 if peer else 1) > MAX_SERIES:
        raise ValueError("too many timeframes for one test")
    wanted = [{"symbol": s, "timeframe": tf} for tf in tfs for s in ([symbol, peer] if peer else [symbol])]
    payload = {"hypotheses": hypotheses, "regions": _list(body, "regions", 8), "symbol": symbol}
    if peer:
        payload["peer_symbol"] = peer
    if "cost_bps" in body:
        payload["cost_bps"] = body["cost_bps"]
    with data.guarded(LAB_DEADLINE_SECONDS):
        prior, source, override = _prior_tests(symbol, body)
        payload["prior_tests"] = prior
        payload["series"] = _series_list(wanted)
        result = math_client.lab("hypothesis_test", payload)
    return _with_prior(result, source, override)


def fantasize(body):
    symbol = _symbol(body.get("symbol"))
    tf = _timeframe(body.get("timeframe", "5m"))
    payload = {"regions": _list(body, "regions", 8), "symbol": symbol, "timeframe": tf}
    for key in ("region", "window", "horizons", "cost_bps"):
        if key in body:
            payload[key] = body[key]
    with data.guarded(LAB_DEADLINE_SECONDS):
        prior, source, override = _prior_tests(symbol, body)
        payload["prior_tests"] = prior
        payload["series"] = _series_list([{"symbol": symbol, "timeframe": tf}])
        result = math_client.lab("fantasize", payload)
    return _with_prior(result, source, override)


def _strict_json(text):
    def pairs(items):
        out = {}
        for key, value in items:
            if key in out:
                raise ValueError("duplicate key")
            out[key] = value
        return out

    def constant(_):
        raise ValueError("non-finite number")

    return json.loads(text, object_pairs_hook=pairs, parse_constant=constant)


def validate_reply(body):
    """Validate a pasted (or Claude's) reply against the DSL in Math."""
    reply = body.get("reply")
    if type(reply) is str:
        if len(reply) > 200_000:
            raise ValueError("REPLY_TOO_LARGE")
        try:
            reply = _strict_json(reply)
        except (ValueError, RecursionError):
            raise ValueError("REPLY_NOT_JSON") from None
    count = body.get("region_count", 0)
    peer = body.get("peer_available", False)
    with data.guarded(LAB_DEADLINE_SECONDS):
        return math_client.lab("validate", {"reply": reply, "region_count": count, "peer_available": peer})


# -- Claude ---------------------------------------------------------------------------
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # never follow a redirect with the API key


_OPENER = urllib.request.build_opener(_NoRedirect)


def _open(request, timeout):
    """One HTTPS exchange; returns (status, bytes). Replaced in tests."""
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            return response.status, response.read(CLAUDE_MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        with exc:
            return exc.code, exc.read(64 * 1024)


def claude_request_body(prompt, schema, model):
    body = {"model": model, "max_tokens": CLAUDE_MAX_TOKENS, "system": SYSTEM_PROMPT,
            "messages": [{"role": "user", "content": prompt}],
            "output_config": {"effort": "medium", "format": {"type": "json_schema", "schema": schema}}}
    if model in CLAUDE_FALLBACK_MODELS:
        body["fallbacks"] = "default"
    return body


def call_claude(prompt, schema):
    """Send the prompt to the Claude API; returns ``{"reply": obj}`` or
    ``{"error": code}``. The key goes only to api.anthropic.com."""
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    model = claude_model()
    body = claude_request_body(prompt, schema, model)
    headers = {"content-type": "application/json", "x-api-key": key,
               "anthropic-version": CLAUDE_API_VERSION}
    if "fallbacks" in body:
        headers["anthropic-beta"] = CLAUDE_FALLBACK_BETA
    request = urllib.request.Request(CLAUDE_URL, data=json.dumps(body).encode(), headers=headers, method="POST")
    try:
        status, raw = _open(request, CLAUDE_TIMEOUT_SECONDS)
    except (OSError, ValueError) as exc:
        return {"model": model, "error": "CLAUDE_UNREACHABLE", "detail": type(exc).__name__}
    if len(raw) > CLAUDE_MAX_RESPONSE_BYTES:
        return {"model": model, "error": "CLAUDE_RESPONSE_TOO_LARGE"}
    try:
        message = _strict_json(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return {"model": model, "error": f"CLAUDE_HTTP_{status}" if status != 200 else "CLAUDE_RESPONSE_NOT_JSON"}
    if status != 200:
        kind = message.get("error", {}).get("type") if type(message) is dict and type(message.get("error")) is dict else None
        return {"model": model, "error": f"CLAUDE_HTTP_{status}",
                "detail": kind if type(kind) is str and re.fullmatch(r"[a-z_]{1,40}", kind) else None}
    if type(message) is not dict:
        return {"model": model, "error": "CLAUDE_RESPONSE_NOT_JSON"}
    stop = message.get("stop_reason")
    served = message.get("model") if type(message.get("model")) is str and MODEL_ID.match(message["model"]) else model
    usage = message.get("usage") if type(message.get("usage")) is dict else {}
    usage = {k: usage[k] for k in ("input_tokens", "output_tokens") if type(usage.get(k)) is int}
    if stop != "end_turn":
        # refusal, max_tokens, schema_enforcement_failed, ...: discard the output.
        return {"model": served, "error": "CLAUDE_STOP_" + (stop.upper() if type(stop) is str and
                                                            re.fullmatch(r"[a-z_]{1,40}", stop) else "UNKNOWN"),
                "usage": usage}
    texts = [b.get("text") for b in message.get("content") or [] if type(b) is dict and b.get("type") == "text"]
    if not texts or type(texts[-1]) is not str:
        return {"model": served, "error": "CLAUDE_NO_TEXT", "usage": usage}
    try:
        reply = _strict_json(texts[-1])
    except (ValueError, RecursionError):
        return {"model": served, "error": "REPLY_NOT_JSON", "usage": usage}
    return {"model": served, "reply": reply, "usage": usage}


def ask_claude(body):
    regions = _list(body, "regions", 8)
    results = _list(body, "results", 16)
    question = body.get("question", "")
    if type(question) is not str or len(question) > 2000:
        raise ValueError("question: at most 2000 characters")
    peer = body.get("peer_symbol")
    payload = {"regions": regions, "results": results, "question": question}
    if peer is not None:
        payload["peer_symbol"] = _symbol(peer, "peer_symbol")
    with data.guarded(LAB_DEADLINE_SECONDS):
        brief = math_client.lab("brief", payload)
    out = {"schema": "terminan.lab.claude.v1", "label": "RESEARCH_DIAGNOSTIC", "decision_use": "FORBIDDEN",
           "trading_authorized": False, "execution_authority": False,
           "prompt_markdown": brief["prompt_markdown"], "request": brief["request"],
           "request_sha256": brief.get("request_sha256"), "reply_schema": brief["reply_schema"],
           "model": claude_model()}
    if not claude_configured():
        return {**out, "mode": "PROMPT_ONLY",
                "note": "ANTHROPIC_API_KEY is not set on the Terminan host: copy the prompt to Claude, "
                        "then paste the JSON reply for validation."}
    answer = call_claude(brief["prompt_markdown"], brief["reply_schema"])
    out.update(model=answer.get("model", out["model"]), usage=answer.get("usage"))
    if "error" in answer:
        return {**out, "mode": "CLAUDE_REJECTED", "reason": answer["error"], "detail": answer.get("detail"),
                "accepted": [], "rejected": []}
    try:
        with data.guarded(LAB_DEADLINE_SECONDS):
            checked = math_client.lab("validate", {"reply": answer["reply"], "region_count": len(regions),
                                                   "peer_available": peer is not None})
    except ValueError as exc:
        # Math refused the reply as a whole (not the expected object).
        return {**out, "mode": "CLAUDE_REJECTED", "reason": str(exc)[:120], "accepted": [], "rejected": []}
    return {**out, "mode": "CLAUDE", "accepted": checked["accepted"], "rejected": checked["rejected"],
            "summary": checked.get("summary"), "notes": checked.get("notes")}


# -- Grid storage -------------------------------------------------------------------------
def items(symbol, kind=None, limit=50):
    _symbol(symbol)
    params = {"symbol": symbol, "limit": max(1, min(int(limit), 200))}
    if kind is not None:
        if kind not in ITEM_KINDS:
            raise ValueError("unknown kind")
        params["kind"] = kind
    with data.guarded(20):
        return data.grid_call("GET", "/research-lab/items", **params)


def _operator_token():
    try:
        return data.operator_token()
    except data.OperatorTokenMissing:
        raise LabRefused(403, data.OperatorTokenMissing.code) from None


def save(body):
    if type(body) is not dict or set(body) - {"kind", "symbol", "title", "body"}:
        raise ValueError("kind, symbol, title, body")
    if body.get("kind") not in ITEM_KINDS:
        raise ValueError("unknown kind")
    _symbol(body.get("symbol"))
    token = _operator_token()
    with data.guarded(20):
        return data.grid_call("POST", "/research-lab/items", body, token=token)


def delete(body):
    item_id = body.get("item_id")
    if type(item_id) is not str or not re.fullmatch(r"[0-9a-f]{32}", item_id):
        raise ValueError("invalid item_id")
    token = _operator_token()
    with data.guarded(20):
        return data.grid_call("POST", "/research-lab/items/delete", {"item_id": item_id}, token=token)


def rule_preview(body):
    return data.grid_call('POST','/research-rules/preview',body)


def rule_submit(body):
    return data.grid_call('POST','/research-rules/runs',body,token=_operator_token())


def rule_runs(symbol):
    _symbol(symbol)
    return data.grid_call('GET','/research-rules/runs',symbol=symbol)


ACTIONS = {"compose": compose, "hypothesis-test": hypothesis_test, "fantasize": fantasize,
           "validate-reply": validate_reply, "ask-claude": ask_claude, "save": save, "delete": delete,
           "rule-preview": rule_preview, "rule-submit": rule_submit}


def status():
    return {"schema": "terminan.lab.status.v1", "claude_configured": claude_configured(),
            "claude_model": claude_model(), "label": "RESEARCH_DIAGNOSTIC"}
