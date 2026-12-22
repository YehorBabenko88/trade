"""Terminan paper view: requests, receipts and display state, no execution.

The next-minute POC paper strategy (ported from meta_analyse at pinned
9d0fb5c79a5da13b23f8daa066035b09f676a6fc) executes in Math. Terminan sends
closed minutes and trades to a Math paper session, and offline replays to
``/math/v1/paper/replay``, over the versioned Math service API. It never
computes POC or fills, connects to an exchange, or submits an order.
"""
from __future__ import annotations

from dataclasses import dataclass
from .contracts import (DataRequirement, StrategyDefinition,
                        StrategyRegistry, strategy_fingerprint)
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import logging
import os
import re
import weakref
from . import math_client
from .paper_ledger import PaperReplayLedger, canonical_json

D = Decimal
LOG = logging.getLogger(__name__)
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


@dataclass(frozen=True)
class OpenPosition:
    """Side of a Math-held paper position (prices stay in Math)."""
    symbol: str
    side: str


@dataclass(frozen=True)
class PaperFill:
    symbol: str
    side: str
    entry: Decimal
    exit: Decimal
    reason: str
    gross: Decimal
    fees: Decimal
    net: Decimal
    exit_time: datetime


@dataclass(frozen=True)
class ClosedMinute:
    """Math-computed POC; source authenticity is NOT implied by this DTO."""
    start: datetime
    poc: Decimal
    complete: bool
    source: str = "UNATTESTED"


@dataclass(frozen=True)
class ExecutionTrade:
    symbol: str
    time: datetime
    price: Decimal


class PaperEngine:
    """Companion view of a Math paper session; Math executes every fill.

    Terminan keeps only presentation state (fills received, open sides).
    Entry/exit decisions, fees and slippage are computed by the Math service
    (``math.paper.session.v1``). Starts disabled; there is no order route.
    """

    _RULES = ("threshold", "stop_pct", "fee_rate")

    def __init__(self, *, notional=D("100"), threshold=D("0.015"),
                 stop_pct=D("0.005"), fee_rate=D("0.0006"),
                 slippage_bps=D("2")):
        values = {"notional": notional, "threshold": threshold, "stop_pct": stop_pct,
                  "fee_rate": fee_rate, "slippage_bps": slippage_bps}
        try:
            decimals = {key: D(str(value)) for key, value in values.items()}
        except ArithmeticError as exc:
            raise ValueError("invalid paper execution parameters") from exc
        if (any(not value.is_finite() or value < 0 for value in decimals.values())
                or decimals["notional"] <= 0 or decimals["fee_rate"] >= 1
                or decimals["slippage_bps"] >= 10000):
            raise ValueError("invalid paper execution parameters")
        self._parameters = {key: str(value) for key, value in decimals.items()}
        self._rules = {key: decimals[key] for key in self._RULES}
        self._pending_rules = set()
        self._session_id = None
        self.positions: dict[str, OpenPosition] = {}
        self.fills: list[PaperFill] = []
        self.enabled = False

    def __getattr__(self, name):
        if name in PaperEngine._RULES:
            return self.__dict__["_rules"][name]
        raise AttributeError(name)

    def __setattr__(self, name, value):
        if name in PaperEngine._RULES:
            number = D(str(value))
            if not number.is_finite() or number < 0 or (name == "fee_rate" and number >= 1):
                raise ValueError("invalid paper execution parameters")
            self._rules[name] = number
            self._pending_rules.add(name)
            return
        object.__setattr__(self, name, value)

    def _session(self, action, **body):
        return math_client.paper_session({"schema": math_client.SESSION_SCHEMA,
                                          "action": action, **body})

    def _send(self, events):
        if self._session_id is None:
            created = self._session("create", parameters=self._parameters)
            self._session_id = created["session_id"]
            self._release = weakref.finalize(self, _release_session, self._session_id)
            self._pending_rules = set(self._RULES)
        if self._pending_rules:
            self._session("configure", session_id=self._session_id, parameters={
                key: str(self._rules[key]) for key in sorted(self._pending_rules)})
            self._pending_rules = set()
        result = self._session("events", session_id=self._session_id,
                               enabled=bool(self.enabled), events=events)
        sides = result.get("position_sides")
        if type(sides) is not dict or result.get("execution_authority") is not False:
            raise math_client.MathUnavailable("MATH_SESSION_RESULT_INVALID")
        self.positions = {symbol: OpenPosition(symbol, side) for symbol, side in sides.items()}
        fills = [_fill(item) for item in result.get("fills", [])]
        self.fills.extend(fills)
        return fills

    @property
    def math_session_open(self):
        """True once any event reached Math (a session exists there)."""
        return self._session_id is not None

    def close(self):
        """Release the Math session (also done when the engine is collected)."""
        if self._session_id is not None:
            self._session_id = None
            self._release()

    @staticmethod
    def _ms(timestamp):
        if not isinstance(timestamp, datetime) or timestamp.tzinfo is None:
            raise ValueError("aware execution timestamp required")
        delta = timestamp.astimezone(timezone.utc) - _EPOCH
        return delta.days * 86400000 + delta.seconds * 1000 + delta.microseconds // 1000

    def on_closed_minute(self, symbol: str, minute: ClosedMinute) -> None:
        if not isinstance(symbol, str) or not symbol:
            raise ValueError("invalid symbol")
        self._send([{"kind": "closed_minute", "symbol": symbol,
                     "start_ms": self._ms(minute.start), "poc": str(minute.poc),
                     "complete": minute.complete is True}])

    def on_gap(self, symbol: str) -> None:
        """Invalidate possible new entries; Math retains existing positions."""
        if not isinstance(symbol, str) or not symbol:
            raise ValueError("invalid symbol")
        self._send([{"kind": "gap", "symbol": symbol}])

    def on_trade(self, trade: ExecutionTrade) -> PaperFill | None:
        if not self.enabled:
            return None  # Math ignores trades for a disabled engine as well.
        if not isinstance(trade.symbol, str) or not trade.symbol:
            raise ValueError("invalid symbol")
        fills = self._send([{"kind": "trade", "symbol": trade.symbol,
                             "time_ms": self._ms(trade.time), "price": str(trade.price)}])
        return fills[-1] if fills else None


def _release_session(session_id):
    # Runs on close() or garbage collection. Math also expires idle sessions,
    # so an unreachable service here only delays the release; it is logged.
    try:
        math_client.paper_session({"schema": math_client.SESSION_SCHEMA,
                                   "action": "close", "session_id": session_id})
    except (math_client.MathUnavailable, ValueError) as exc:
        LOG.warning("Math paper session release deferred to idle expiry: %s",
                    type(exc).__name__)


def _fill(item):
    try:
        return PaperFill(item["symbol"], item["side"], D(item["entry"]), D(item["exit"]),
                         item["reason"], D(item["gross"]), D(item["fees"]), D(item["net"]),
                         _EPOCH + timedelta(milliseconds=item["exit_time_ms"]))
    except (KeyError, TypeError, ArithmeticError) as exc:
        raise math_client.MathUnavailable("MATH_SESSION_RESULT_INVALID") from exc


# One application registry instance, using the ONLY implementation owned by
# terminan.contracts. Registration is inert: no workers, collectors or orders.
STRATEGIES = StrategyRegistry()
STRATEGIES.register(StrategyDefinition(
    id="meta.poc.next_minute",
    version="1",
    requirements=(
        DataRequirement("public_trades"),
        DataRequirement("candles", ("1m",), required=False),
    ),
    implementation=PaperEngine,
))


REPLAY_SCHEMA = "terminan.paper.replay.v1"
REPLAY_RESULT = "terminan.paper.result.v1"
MATH_REPLAY_SCHEMA = "terminan.paper.replay.v2"  # Math's replay request schema
MATH_STRATEGY_ID = "poc_next_minute"  # Math's id for meta.poc.next_minute
_MAX_EVENTS = 1024
_SYMBOL = re.compile(r"[A-Z0-9]{2,30}")
_RUN_ID = re.compile(r"[A-Za-z0-9_.:-]{1,64}")


def _timestamp(value):
    if type(value) is not int or not 0 <= value <= 4102444800000:
        raise ValueError("invalid UTC millisecond timestamp")
    return _EPOCH + timedelta(milliseconds=value)


def _serialize(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: _serialize(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_serialize(item) for item in value]
    return value


def replay_paper(request):
    """Forward a bounded *offline* paper replay to Math, never market orders.

    Math computes every POC and fill (``/math/v1/paper/replay``).
    The request's source SHA is caller-supplied, NOT authenticated Grid data.
    Set TERMINAN_PAPER_LEDGER to a dedicated local SQLite file to retain
    completed receipts. Without it, replay stays stateless. A configured
    ledger must successfully record the receipt before replay returns it.
    An exact retry reads the committed receipt even if the strategy is now
    disabled. The registry still controls admission of all new runs.
    """
    expected = {"schema", "run_id", "source", "parameters", "events"}
    if (type(request) is not dict or
            set(request) not in (expected, expected | {"strategy"},
                                 expected | {"comparison"},
                                 expected | {"strategy", "comparison"}) or
            request["schema"] != REPLAY_SCHEMA or
            type(request["run_id"]) is not str or
            not _RUN_ID.fullmatch(request["run_id"])):
        raise ValueError("invalid paper replay contract")
    request_bytes = canonical_json(request)
    if len(request_bytes) > 262144:
        raise ValueError("paper replay body limit")
    events = request["events"]
    params = request["parameters"]
    if (type(events) is not list or not 1 <= len(events) <= _MAX_EVENTS or
            type(params) is not dict or
            not set(params).issubset({
                "notional", "threshold", "stop_pct", "fee_rate", "slippage_bps"
            }) or any(type(value) is not str for value in params.values())):
        raise ValueError("paper replay policy or event limit")
    if (type(request["source"]) is not dict or
            set(request["source"]) != {"snapshot_sha256", "as_of_ms", "units"}):
        raise ValueError("invalid Math source envelope")
    source = request["source"]
    digest = source["snapshot_sha256"]
    if (type(digest) is not str or len(digest) != 64
            or any(char not in "0123456789abcdef" for char in digest)
            or type(source["as_of_ms"]) is not int
            or not 0 <= source["as_of_ms"] <= 2**63 - 1
            or source["units"] != {"price": "quote/base", "volume": "base"}):
        raise ValueError("invalid source identity or units")

    # Grid historical variant/fold metadata is a *caller assertion*, not a
    # qualified Grid dataset or proof that a non-POC strategy was executed.
    # Only the actual registered POC BASE algorithm is currently supported.
    comparison = request.get("comparison")
    if "comparison" in request and comparison is None:
        raise ValueError("missing Grid comparison context")
    if comparison is not None:
        if (type(comparison) is not dict or set(comparison) != {
                "schema", "dataset_id", "dataset_hash", "strategy_name",
                "setup", "variant", "fold", "comparison_group", "symbol"
        } or comparison["schema"] != "terminan.grid.comparison.v1"
                or type(comparison["dataset_id"]) is not str
                or not _RUN_ID.fullmatch(comparison["dataset_id"])
                or type(comparison["dataset_hash"]) is not str
                or not re.fullmatch("[0-9a-f]{64}", comparison["dataset_hash"])
                or comparison["strategy_name"] != "meta.poc.next_minute"
                or comparison["setup"] != "POC"
                or comparison["variant"] != "BASE"
                or type(comparison["fold"]) is not int
                or not 0 <= comparison["fold"] <= 1000
                or type(comparison["symbol"]) is not str
                or not _SYMBOL.fullmatch(comparison["symbol"])
                or comparison["comparison_group"] != (
                    request["run_id"] + ":" + comparison["symbol"] + ":POC")
                or any(type(item) is not dict or
                       item.get("symbol") != comparison["symbol"]
                       for item in events)):
            raise ValueError("unqualified Grid comparison context")
    request_sha256 = sha256(request_bytes).hexdigest()
    ledger_path = os.environ.get("TERMINAN_PAPER_LEDGER")
    ledger = PaperReplayLedger(ledger_path) if ledger_path else None
    if ledger is not None:
        existing = ledger.read(request["run_id"], request_sha256)
        if existing is not None:
            return existing
    # New replays use the same registry. V1 requests can omit the descriptor
    # for backwards compatibility with the original offline replay request.
    definition = STRATEGIES.discover()[0]
    choice = request.get("strategy", {
        "id": definition.id, "version": definition.version,
    })
    if (type(choice) is not dict or set(choice) != {"id", "version"}
            or type(choice["id"]) is not str
            or type(choice["version"]) is not str
            or choice["id"] != definition.id
            or choice["version"] != definition.version
            or not definition.enabled):
        raise ValueError("strategy not registered or disabled")
    previous_ms = -1
    for event in events:
        if type(event) is not dict or "kind" not in event:
            raise ValueError("invalid paper replay event")
        stamp = event.get("event_ms")
        _timestamp(stamp)
        if stamp < previous_ms:
            raise ValueError("out-of-order replay events")
        previous_ms = stamp
    if source["as_of_ms"] < previous_ms:
        raise ValueError("replay events after source as_of_ms")
    math_request = {
        "schema": MATH_REPLAY_SCHEMA,
        "run_id": request["run_id"],
        "source": source,
        "parameters": params,
        "events": events,
    }
    if comparison is not None:
        math_request["comparison"] = {
            **comparison,
            "schema": "terminan.market_data.comparison.v1",
            "strategy_name": MATH_STRATEGY_ID,
        }
    executed = math_client.paper_replay(math_request)
    if (type(executed) is not dict
            or executed.get("execution_authority") is not False
            or executed.get("trading_authorized") is not False
            or executed.get("status") != "OFFLINE_UNATTESTED"
            or executed.get("run_id") != request["run_id"]
            or executed.get("events_processed") != len(events)
            or type(executed.get("fills")) is not list
            or type(executed.get("open_positions")) is not dict
            or type(executed.get("result_sha256")) is not str):
        raise math_client.MathUnavailable("MATH_REPLAY_RESULT_INVALID")
    result = {
        "schema": REPLAY_RESULT,
        "run_id": request["run_id"],
        "strategy": {
            "id": definition.id,
            "version": definition.version,
            "fingerprint": strategy_fingerprint(definition),
        },
        "status": "OFFLINE_UNATTESTED",
        "provenance": "CALLER_SUPPLIED_UNATTESTED",
        "execution_authority": False,
        "trading_authorized": False,
        "source": request["source"],
        "request_sha256": request_sha256,
        "events_processed": len(events),
        "fills": executed["fills"],
        "open_positions": executed["open_positions"],
        "executed_by": {
            "api": math_client.API,
            "schema": executed.get("schema"),
            "strategy": executed.get("strategy"),
            "result_sha256": executed["result_sha256"],
        },
    }
    if comparison is not None:
        result["comparison"] = {
            **comparison,
            "status": "CALLER_SUPPLIED_UNATTESTED",
            "dataset_qualified": False,
            "strategy_executed": "meta.poc.next_minute",
            "history_requirements": [
                {"dataset": requirement.dataset,
                 "timeframes": list(requirement.timeframes),
                 "required": requirement.required,
                 "coverage_verified": False}
                for requirement in definition.requirements
            ],
        }
        result["receipt_checkpoint"] = {
            "state": "COMPLETE_RESULT_ONLY",
            "resumable": False,
            "events_processed": len(events),
            "request_sha256": request_sha256,
        }
    result["result_sha256"] = sha256(canonical_json(result)).hexdigest()
    if ledger is not None:
        return ledger.record(result)
    return result
