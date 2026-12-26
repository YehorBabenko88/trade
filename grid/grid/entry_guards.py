"""The latest entry-guard report of the strategy audit, read only.

``math/scripts/strategy_audit/run_guards.py`` checks whether every audited
strategy entered where its own conditions say (a level was there and known
before the signal, the fill came after it, the take-profit nets 1 %...) and
writes ``entry-guards.json`` to a directory. This endpoint serves that file for
Terminan: from ``<ENTRY_GUARD_REPORT_DIR>/<SYMBOL>/entry-guards.json`` or, for the
symbol it names, ``<ENTRY_GUARD_REPORT_DIR>/entry-guards.json``. No database, no
migration; the file is bounded in size and the answer in rows. Research only:
``trading_authorized`` is always false.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from fastapi import APIRouter, Header, HTTPException

from .market_api import validate_symbol

MAX_BYTES = 16 * 1024 * 1024
MAX_STRATEGIES = 500
MAX_EXAMPLES = 5
SCHEMA = "math.entry-guards.v1"
VERDICTS = {"MATCH", "VIOLATIONS", "INSUFFICIENT_DATA"}


def report_path(directory, symbol):
    """The report of ``symbol`` under ``directory`` (None: none there)."""
    root = Path(directory)
    for path in (root / symbol / "entry-guards.json", root / "entry-guards.json"):
        if path.is_file():
            return path
    return None


def _number(x):
    return x if isinstance(x, (int, float)) and not isinstance(x, bool) else None


def shape(doc, symbol, details=True):
    """Only the known fields of a report, bounded; refuse a report of another symbol or schema."""
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA or doc.get("symbol") != symbol:
        return None
    strategies = []
    for s in (doc.get("strategies") or [])[:MAX_STRATEGIES]:
        if not isinstance(s, dict) or s.get("verdict") not in VERDICTS:
            continue
        rows = []
        for r in s.get("conditions") or []:
            if not isinstance(r, dict):
                continue
            row = {k: r.get(k) for k in ("condition", "check", "source", "claim")}
            row["policy"] = r.get("policy") is True
            row.update({k: _number(r.get(k)) for k in ("entries", "pass", "fail", "unknown", "violation_share",
                                                        "violation_share_of_all", "unknown_share")})
            if details:
                row["examples"] = list(r.get("examples") or [])[:MAX_EXAMPLES]
                row["unknown_examples"] = list(r.get("unknown_examples") or [])[:MAX_EXAMPLES]
            rows.append(row)
        strategies.append({"strategy": str(s.get("strategy")), "entries": _number(s.get("entries")),
                           "verdict": s["verdict"], "verdict_ru": s.get("verdict_ru"),
                           "policy_verdict": s.get("policy_verdict") if s.get("policy_verdict") in VERDICTS else None,
                           "policy_verdict_ru": s.get("policy_verdict_ru"), "conditions": rows})
    return {"schema": "grid.entry-guards.v1", "symbol": symbol, "generated_at": doc.get("generated_at"),
            "first": doc.get("first"), "through": doc.get("through"), "minutes": _number(doc.get("minutes")),
            "book_rows": _number(doc.get("book_rows")), "strategies": strategies,
            "contracts": (doc.get("contracts") or [])[:MAX_STRATEGIES] if details else None, "trading_authorized": False}


def read_report(directory, symbol, details=True):
    path = report_path(directory, symbol)
    if path is None:
        raise HTTPException(404, "no entry-guard report for this symbol")
    if path.stat().st_size > MAX_BYTES:
        raise HTTPException(413, "entry-guard report too large")
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise HTTPException(502, "entry-guard report unreadable")
    out = shape(doc, symbol, details)
    if out is None:
        raise HTTPException(404, "no entry-guard report for this symbol")
    return out


def build_router(report_dir, read_auth):
    """``report_dir()``: the configured directory ('' = not configured)."""
    router = APIRouter()

    @router.get("/research/v1/entry-guards")
    async def entry_guards(symbol: str = "BTCUSDT", details: bool = True, x_grid_token: str = Header(default="")):
        read_auth(x_grid_token)
        validate_symbol(symbol)
        directory = report_dir()
        if not directory:
            raise HTTPException(404, "entry-guard reports are not configured (ENTRY_GUARD_REPORT_DIR)")
        return await asyncio.to_thread(read_report, directory, symbol, details)

    return router
