"""Claude calls of the research orchestrator (optional, strict JSON, no key leakage).

The orchestrator uses a language model for two things only: proposing
hypotheses (StrategySpec-shaped JSON through a strict output schema) and
explaining results. Everything it sees is built here from PLANNER views:
registry descriptions, the plan, development verdicts and campaign summaries.
Holdout numbers never enter a prompt (``assert_no_holdout`` is applied to every
prompt and a test checks the exact text).

The key is read from ``ANTHROPIC_API_KEY`` on the host running the
orchestrator and sent only to ``api.anthropic.com`` (no redirects). It is
never logged, stored or returned. Without a key the call is SKIPPED (cached as
such) and the orchestration continues with its deterministic nodes.

Same HTTP pattern as Terminan's lab (``terminan/terminan/lab.py``).
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request

CLAUDE_URL = "https://api.anthropic.com/v1/messages"
CLAUDE_API_VERSION = "2026-10-21"
CLAUDE_FALLBACK_BETA = "server-side-fallback-2026-07-01"
CLAUDE_FALLBACK_MODELS = ("claude-opus-5-6", "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-6",
                          "claude-sonnet-5-5", "claude-fable-5-2", "claude-fable-5-1")
DEFAULT_MODEL = "claude-opus-5-6"
MODEL_ID = re.compile(r"^[a-z0-9][a-z0-9.-]{2,63}$")
TIMEOUT_SECONDS = 180
MAX_TOKENS = 8000
MAX_RESPONSE_BYTES = 2 << 20
SYSTEM_PROMPT = ("You are a careful quantitative research assistant inside a research orchestrator. "
                 "You only propose testable strategy hypotheses as JSON in the given schema, built from "
                 "the listed registry methods; you never write code. Most hypotheses fail out of sample "
                 "after costs: prefer few, distinct, falsifiable ideas. You never see holdout results.")
# Words that only appear in holdout material; a prompt containing them is refused.
HOLDOUT_MARKERS = ("HOLDOUT_PASSED", "holdout_result", "final_verdict", "\"metrics\": {\"bars\"")


class PromptLeak(ValueError):
    pass


def model():
    raw = os.environ.get("GRID_RESEARCH_CLAUDE_MODEL", "").strip() or DEFAULT_MODEL
    if not MODEL_ID.match(raw):
        raise ValueError("GRID_RESEARCH_CLAUDE_MODEL is not a model id")
    return raw


def configured():
    return bool(os.environ.get("ANTHROPIC_API_KEY", "").strip())


def assert_no_holdout(prompt):
    for marker in HOLDOUT_MARKERS:
        if marker in prompt:
            raise PromptLeak(f"prompt contains holdout material ({marker})")
    return prompt


def strict_json(text):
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


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None  # never follow a redirect with the API key


_OPENER = urllib.request.build_opener(_NoRedirect)


def _open(request, timeout):
    """One HTTPS exchange; returns (status, bytes). Replaced in tests."""
    try:
        with _OPENER.open(request, timeout=timeout) as response:
            return response.status, response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        with exc:
            return exc.code, exc.read(64 * 1024)


def request_body(prompt, schema, model_id):
    body = {"model": model_id, "max_tokens": MAX_TOKENS, "system": SYSTEM_PROMPT,
            "messages": [{"role": "user", "content": prompt}]}
    if schema is not None:
        body["output_config"] = {"effort": "medium", "format": {"type": "json_schema", "schema": schema}}
    if model_id in CLAUDE_FALLBACK_MODELS:
        body["fallbacks"] = "default"
    return body


def call_claude(prompt, schema):
    """Blocking call. Returns ``{"model", "reply"|"text", "usage"}`` or ``{"model", "error"}``."""
    assert_no_holdout(prompt)
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    model_id = model()
    if not key:
        return {"model": model_id, "error": "NO_API_KEY"}
    body = request_body(prompt, schema, model_id)
    headers = {"content-type": "application/json", "x-api-key": key, "anthropic-version": CLAUDE_API_VERSION}
    if "fallbacks" in body:
        headers["anthropic-beta"] = CLAUDE_FALLBACK_BETA
    request = urllib.request.Request(CLAUDE_URL, data=json.dumps(body).encode(), headers=headers, method="POST")
    try:
        status, raw = _open(request, TIMEOUT_SECONDS)
    except (OSError, ValueError) as exc:
        return {"model": model_id, "error": "CLAUDE_UNREACHABLE", "detail": type(exc).__name__}
    if len(raw) > MAX_RESPONSE_BYTES:
        return {"model": model_id, "error": "CLAUDE_RESPONSE_TOO_LARGE"}
    try:
        message = strict_json(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return {"model": model_id, "error": f"CLAUDE_HTTP_{status}" if status != 200 else "CLAUDE_RESPONSE_NOT_JSON"}
    if status != 200 or type(message) is not dict:
        return {"model": model_id, "error": f"CLAUDE_HTTP_{status}"}
    stop = message.get("stop_reason")
    served = message.get("model") if type(message.get("model")) is str and MODEL_ID.match(message["model"]) else model_id
    usage = message.get("usage") if type(message.get("usage")) is dict else {}
    usage = {k: usage[k] for k in ("input_tokens", "output_tokens") if type(usage.get(k)) is int}
    if stop != "end_turn":
        tag = stop.upper() if type(stop) is str and re.fullmatch(r"[a-z_]{1,40}", stop) else "UNKNOWN"
        return {"model": served, "error": "CLAUDE_STOP_" + tag, "usage": usage}
    texts = [b.get("text") for b in message.get("content") or [] if type(b) is dict and b.get("type") == "text"]
    if not texts or type(texts[-1]) is not str:
        return {"model": served, "error": "CLAUDE_NO_TEXT", "usage": usage}
    if schema is None:
        return {"model": served, "text": texts[-1][:20_000], "usage": usage}
    try:
        reply = strict_json(texts[-1])
    except (ValueError, RecursionError):
        return {"model": served, "error": "REPLY_NOT_JSON", "usage": usage}
    return {"model": served, "reply": reply, "usage": usage}


# ------------------------------------------------------------------ prompts

def proposal_schema(nodes):
    param = {"type": "object", "additionalProperties": False, "required": ["name", "value"],
             "properties": {"name": {"type": "string"}, "value": {"type": "number"}}}
    step = {"type": "object", "additionalProperties": False, "required": ["method", "params"],
            "properties": {"method": {"type": "string"}, "params": {"type": "array", "items": param}}}
    feature = {"type": "object", "additionalProperties": False, "required": ["id", "chain"],
               "properties": {"id": {"type": "string"}, "chain": {"type": "array", "items": step}}}
    condition = {"type": "object", "additionalProperties": False,
                 "required": ["feature", "op", "threshold_kind", "threshold"],
                 "properties": {"feature": {"type": "string"}, "op": {"type": "string", "enum": [">", "<"]},
                                "threshold_kind": {"type": "string", "enum": ["train_quantile", "train_zscore"]},
                                "threshold": {"type": "number"}}}
    spec = {"type": "object", "additionalProperties": False, "required": ["name", "features", "entry", "exit"],
            "properties": {
                "name": {"type": "string"}, "features": {"type": "array", "items": feature},
                "entry": {"type": "object", "additionalProperties": False, "required": ["mode", "side", "conditions"],
                          "properties": {"mode": {"type": "string", "enum": ["linear_forecast", "threshold"]},
                                         "side": {"type": "string", "enum": ["long", "short", "both"]},
                                         "conditions": {"type": "array", "items": condition}}},
                "exit": {"type": "object", "additionalProperties": False, "required": ["max_holding_bars"],
                         "properties": {"max_holding_bars": {"type": "integer"}}}}}
    item = {"type": "object", "additionalProperties": False, "required": ["node", "rationale", "spec"],
            "properties": {"node": {"type": "string", "enum": list(nodes)}, "rationale": {"type": "string"},
                           "spec": spec}}
    return {"type": "object", "additionalProperties": False, "required": ["hypotheses"],
            "properties": {"hypotheses": {"type": "array", "items": item}}}


def proposal_prompt(plan, methods, prior, max_items=4):
    """Prompt from planner views only. ``methods``: registry entries (name,
    family, inputs, output); ``prior``: experiment planner summaries."""
    lines = [
        "Propose at most %d new strategy hypotheses for a walk-forward research campaign." % max_items,
        "Each hypothesis is a StrategySpec fragment: features are typed chains of the registry methods",
        "below (a step's first input is the previous step's output), the entry is linear_forecast on the",
        "first feature or threshold conditions on training-quantiles/z-scores. Unknown methods are refused.",
        "Costs: taker fee, spread and slippage are charged; the result is judged after costs at matched",
        "risk against buy-and-hold, a moving-average trend and the same chain without each link.",
        "",
        "PLAN: " + json.dumps({"symbols": plan["symbols"], "timeframes": plan["timeframes"],
                               "peer_symbol": plan.get("peer_symbol"), "folds": plan["folds"]}, sort_keys=True),
        "",
        "REGISTRY METHODS (name | family | inputs | output):",
    ]
    for m in methods:
        lines.append(f"- {m['name']} | {m['family']} | {m['inputs']} | {m['output']}")
    lines += ["", "PRIOR RESEARCH (development verdicts only; the final holdout is sealed):"]
    for p in prior or []:
        lines.append("- " + json.dumps(p, sort_keys=True))
    if not prior:
        lines.append("- none")
    return assert_no_holdout("\n".join(lines))


def explanation_prompt(reports):
    lines = ["Explain in plain Russian, in at most 8 sentences per hypothesis, what the measured",
             "contribution of each math layer to after-cost PnL at matched risk says, and why the verdict",
             "follows. Do not speculate beyond the numbers. The final holdout is sealed and not shown.", ""]
    for r in reports:
        lines.append(json.dumps(r, sort_keys=True, default=str))
    return assert_no_holdout("\n".join(lines))
