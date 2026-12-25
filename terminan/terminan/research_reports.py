"""Read-only views of Grid's research orchestrator for the «Стратегии на истории» tab.

``/api/research/orchestrations``          -> compact list of orchestrations
``/api/research/campaign-report?id=UUID`` -> the per-hypothesis campaign report

Both are Grid READ routes (``/research/v1/...``) called with Terminan's Grid
token. Nothing here approves, submits or reveals: operator actions stay on
Grid's operator routes. The final holdout is sealed in campaign reports.
"""
from __future__ import annotations

import uuid

from . import data, system

MAX_LIMIT = 50


def orchestrations(limit=20):
    if data.grid_endpoint() is None:
        return {"configured": False, "orchestrations": []}
    limit = max(1, min(int(limit), MAX_LIMIT))
    body = data.grid_call("GET", "/research/v1/orchestrations", limit=limit)
    rows = body.get("orchestrations") if type(body) is dict else None
    out = []
    for o in rows if type(rows) is list else []:
        if type(o) is not dict:
            continue
        props = [p for p in o.get("proposals") or [] if type(p) is dict]
        out.append({"orchestration_id": o.get("orchestration_id"), "name": o.get("name"), "engine": o.get("engine"),
                    "status": o.get("status"), "waiting": o.get("waiting"), "paused": o.get("paused"),
                    "estimate": {k: (o.get("estimate") or {}).get(k) for k in
                                 ("evaluations", "core_hours", "wall_hours", "cores", "cpu_seconds_per_evaluation")},
                    "hypotheses": [{k: p.get(k) for k in ("node", "source", "chain", "status", "verdict", "campaign_id",
                                                          "refusal", "lean", "experiment_holdout_state")}
                                   for p in props]})
    return {"configured": True, "orchestrations": out, "trading_authorized": False}


def campaign_report(campaign_id):
    try:
        cid = str(uuid.UUID(str(campaign_id)))
    except ValueError:
        raise ValueError("INVALID_CAMPAIGN_ID") from None
    if data.grid_endpoint() is None:
        raise data.GridUnavailable("TERMINAN_GRID_URL not set")
    try:
        return data.grid_call("GET", f"/research/v1/campaigns/{cid}/report")
    except data.GridRefused as exc:
        if exc.status == 404:
            raise system.NotFound() from None
        raise
