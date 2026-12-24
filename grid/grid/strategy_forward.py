"""Paper-forward of a frozen research strategy on new data (simulation only).

Only an experiment whose holdout was revealed and passed (``verdict =
HOLDOUT_PASSED``, not contaminated) can start a forward run, and only through
an operator action that restates the experiment's ``spec_sha256`` and
pre-declares the re-evaluation rules. The run freezes:

* the spec document and its ``spec_sha256`` (checked by Math on every tick: a
  mismatch halts the run), the final model fitted by the protocol (parameters,
  thresholds, regression), and the rules — all immutable (DB trigger);
* a dedicated paper account ``fw-<id>`` with the spec's fee/slippage model, so
  its statistics are ``/paper/v1/stats?account=fw-<id>``.

``StrategyForwardRunner`` (CONTROL, pause-gated like the paper matcher): on
each newly closed bar of the spec's timeframe it builds the bars from stored
1m history, asks Math for the decision (``strategy_forward_decision``) and
places market orders into the existing paper engine with
``source='strategy-forward'``. There is no exchange path: orders are
``paper_orders`` rows filled by ``PaperMatcher`` against recorded trades and
books. While paused the runner reads only the gate; bars that closed during a
pause are not traded afterwards (``skipped_bars`` counts them).

Re-evaluation rules (pre-declared, enforced here):
``max_days`` (run expires), ``max_drawdown_fraction`` (equity drawdown of the
account's closed trades stops the run and flattens it), ``review_after_trades``
(marks the run ``review_due`` for an operator review; the spec is never
re-tuned in place — a new spec is a new experiment).
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from decimal import ROUND_DOWN, Decimal as D

from . import paper_trading
from .compute_history import build_market_history
from .research_experiments import AUTHORITY, HEX64, TIMEFRAME_MS, _dumps, _json

log = logging.getLogger("strategy_forward")

SOURCE = "strategy-forward"
LOOKBACK_BARS = 320
MAX_ACTIVE_RUNS = 16
PAUSED_POLL_SECONDS = 10
RULE_KEYS = {"max_days", "max_drawdown_fraction", "review_after_trades"}

SCHEMA = [
"""CREATE TABLE IF NOT EXISTS strategy_forward_runs(
run_id uuid PRIMARY KEY,
experiment_id text NOT NULL REFERENCES research_experiments(experiment_id),
spec_sha256 text NOT NULL CHECK(spec_sha256 ~ '^[0-9a-f]{64}$'),
spec jsonb NOT NULL, frozen_model jsonb NOT NULL, rules jsonb NOT NULL,
symbols jsonb NOT NULL, timeframe text NOT NULL,
account text NOT NULL UNIQUE CHECK(account ~ '^fw-[a-z0-9]{1,29}$'),
status text NOT NULL DEFAULT 'ACTIVE' CHECK(status IN('ACTIVE','STOPPED','EXPIRED','HALTED')),
cursor_ms bigint, positions jsonb NOT NULL DEFAULT '{}'::jsonb,
decisions integer NOT NULL DEFAULT 0, orders integer NOT NULL DEFAULT 0, skipped_bars integer NOT NULL DEFAULT 0,
review_due boolean NOT NULL DEFAULT false, last_decision jsonb, stop_reason text,
started_by text NOT NULL, started_at timestamptz NOT NULL DEFAULT now(), stopped_at timestamptz,
trading_authorized boolean NOT NULL DEFAULT false CHECK(NOT trading_authorized),
execution_authority boolean NOT NULL DEFAULT false CHECK(NOT execution_authority))""",
"CREATE INDEX IF NOT EXISTS strategy_forward_runs_status_idx ON strategy_forward_runs(status,started_at)",
"""CREATE UNIQUE INDEX IF NOT EXISTS strategy_forward_runs_one_active_idx ON strategy_forward_runs(experiment_id)
WHERE status='ACTIVE'""",
# The frozen strategy, its rules and its account never change after start.
"""CREATE OR REPLACE FUNCTION strategy_forward_frozen() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.experiment_id<>OLD.experiment_id OR NEW.spec_sha256<>OLD.spec_sha256 OR NEW.spec IS DISTINCT FROM OLD.spec
     OR NEW.frozen_model IS DISTINCT FROM OLD.frozen_model OR NEW.rules IS DISTINCT FROM OLD.rules
     OR NEW.symbols IS DISTINCT FROM OLD.symbols OR NEW.timeframe<>OLD.timeframe OR NEW.account<>OLD.account THEN
    RAISE EXCEPTION 'paper-forward strategy is frozen';
  END IF;
  IF OLD.status<>'ACTIVE' AND NEW.status<>OLD.status THEN
    RAISE EXCEPTION 'a finished paper-forward run cannot be restarted';
  END IF;
  RETURN NEW;
END $$""",
"""CREATE TRIGGER strategy_forward_runs_frozen BEFORE UPDATE ON strategy_forward_runs
FOR EACH ROW EXECUTE FUNCTION strategy_forward_frozen()""",
"""CREATE TRIGGER strategy_forward_runs_no_delete BEFORE DELETE ON strategy_forward_runs
FOR EACH ROW EXECUTE FUNCTION research_append_only()""",
# Paper orders of the forward runner are tagged as such (no exchange path).
"ALTER TABLE paper_orders DROP CONSTRAINT IF EXISTS paper_orders_source_check",
"""ALTER TABLE paper_orders ADD CONSTRAINT paper_orders_source_check
CHECK(source IN('terminal','matcher','strategy-forward'))""",
]


class ForwardRefused(Exception):
    def __init__(self, code, detail=""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code, self.detail = code, detail


def _rules(raw):
    if type(raw) is not dict or set(raw) != RULE_KEYS:
        raise ForwardRefused("RULES_REQUIRED", f"pre-declare exactly {sorted(RULE_KEYS)}")
    days, dd, trades = raw["max_days"], raw["max_drawdown_fraction"], raw["review_after_trades"]
    if type(days) is not int or not 1 <= days <= 365:
        raise ForwardRefused("BAD_RULES", "max_days 1..365")
    if type(dd) not in (int, float) or not 0 < dd <= 1:
        raise ForwardRefused("BAD_RULES", "max_drawdown_fraction in (0, 1]")
    if type(trades) is not int or not 5 <= trades <= 10_000:
        raise ForwardRefused("BAD_RULES", "review_after_trades 5..10000")
    return {"max_days": days, "max_drawdown_fraction": float(dd), "review_after_trades": trades}


def _math():
    import market_compute_api
    return market_compute_api


def spec_sha(spec):
    return _math().strategy_spec({"schema": "math.strategy.spec.request.v1", "spec": spec})["spec_sha256"]


async def start_run(pool, experiment_id, spec_sha256, rules, actor="operator"):
    """Operator action: start paper-forward of a HOLDOUT_PASSED experiment."""
    if type(spec_sha256) is not str or not HEX64.match(spec_sha256):
        raise ForwardRefused("SPEC_SHA_REQUIRED", "restate the experiment's spec_sha256")
    rules = _rules(rules)
    async with pool.acquire() as con:
        async with con.transaction():
            row = await con.fetchrow("SELECT * FROM research_experiments WHERE experiment_id=$1 FOR UPDATE",
                                     experiment_id)
            if row is None:
                raise ForwardRefused("UNKNOWN_EXPERIMENT")
            if row["verdict"] != "HOLDOUT_PASSED" or row["holdout_state"] != "REVEALED" or row["contaminated"]:
                raise ForwardRefused("NOT_HOLDOUT_PASSED", "only a revealed, passed, uncontaminated holdout")
            if row["spec_sha256"] != spec_sha256:
                raise ForwardRefused("SPEC_MISMATCH", "spec_sha256 differs from the experiment")
            spec = _json(row["spec"])
            if spec_sha(spec) != spec_sha256:
                raise ForwardRefused("SPEC_MISMATCH", "stored spec does not hash to spec_sha256")
            holdout = _json(row["holdout_result"]) or {}
            frozen = holdout.get("final_model")
            if not isinstance(frozen, dict) or "model" not in frozen:
                raise ForwardRefused("NO_FROZEN_MODEL")
            if await con.fetchval("""SELECT count(*) FROM strategy_forward_runs WHERE status='ACTIVE'""") \
                    >= MAX_ACTIVE_RUNS:
                raise ForwardRefused("TOO_MANY_RUNS", str(MAX_ACTIVE_RUNS))
            existing = await con.fetchrow("""SELECT run_id FROM strategy_forward_runs WHERE experiment_id=$1
                AND status='ACTIVE'""", experiment_id)
            if existing is not None:
                raise ForwardRefused("ALREADY_RUNNING", str(existing["run_id"]))
            dv = _json(row["data_version"])
            run_id = uuid.uuid4()
            account = "fw-" + run_id.hex[:12]
            cost = spec["cost_model"]
            await con.execute("""INSERT INTO paper_accounts(account,starting_balance,maker_fee_rate,taker_fee_rate,
                fallback_slippage_bps) VALUES($1,$2,$3,$4,$5)""", account, D(str(spec["sizing"]["capital"])),
                              D(str(cost["maker_fee_rate"])), D(str(cost["taker_fee_rate"])),
                              D(str(cost["fallback_slippage_bps"])))
            await con.execute("""INSERT INTO strategy_forward_runs(run_id,experiment_id,spec_sha256,spec,frozen_model,
                rules,symbols,timeframe,account,started_by) VALUES($1,$2,$3,$4::jsonb,$5::jsonb,$6::jsonb,$7::jsonb,
                $8,$9,$10)""", run_id, experiment_id, spec_sha256, _dumps(spec), _dumps(frozen), _dumps(rules),
                              _dumps(dv["symbols"]), dv["timeframe"], account, str(actor)[:64])
    return await get_run(pool, run_id)


async def stop_run(pool, run_id, reason="operator stop", status="STOPPED"):
    row = await pool.fetchrow("""UPDATE strategy_forward_runs SET status=$2,stop_reason=$3,stopped_at=now()
        WHERE run_id=$1 AND status='ACTIVE' RETURNING account,symbols,positions""", run_id, status, reason[:200])
    if row is None:
        return None
    for symbol in _json(row["symbols"]) or []:
        try:
            await paper_trading.close_position(pool, row["account"],
                                               {"client_id": f"fw:{run_id.hex[:8]}:{symbol}:stop"[:64],
                                                "symbol": symbol}, actor=SOURCE, source=SOURCE)
        except paper_trading.Rejected:
            pass
    return await get_run(pool, run_id)


def run_view(row):
    return {"run_id": str(row["run_id"]), "experiment_id": row["experiment_id"], "spec_sha256": row["spec_sha256"],
            "account": row["account"], "stats_url": f"/paper/v1/stats?account={row['account']}",
            "symbols": _json(row["symbols"]), "timeframe": row["timeframe"], "status": row["status"],
            "rules": _json(row["rules"]), "cursor_ms": row["cursor_ms"], "positions": _json(row["positions"]),
            "decisions": row["decisions"], "orders": row["orders"], "skipped_bars": row["skipped_bars"],
            "review_due": row["review_due"], "last_decision": _json(row["last_decision"]),
            "stop_reason": row["stop_reason"], "started_ms": int(row["started_at"].timestamp() * 1000),
            "source": SOURCE, "simulation": True, **AUTHORITY}


async def get_run(pool, run_id):
    row = await pool.fetchrow("SELECT * FROM strategy_forward_runs WHERE run_id=$1", run_id)
    return run_view(row) if row else None


# ------------------------------------------------------------------ bars

def aggregate_bars(candles, step, through_ms):
    """Complete ``step`` bars (every minute present) closed by ``through_ms``."""
    per = step // 60_000
    groups = {}
    for c in candles:
        groups.setdefault(c["open_time"] // step * step, []).append(c)
    bars = []
    for t in sorted(groups):
        rows = groups[t]
        if len(rows) != per or t + step - 60_000 > through_ms:
            continue
        rows.sort(key=lambda r: r["open_time"])
        bars.append([t, float(rows[0]["open"]), max(float(r["high"]) for r in rows),
                     min(float(r["low"]) for r in rows), float(rows[-1]["close"]),
                     sum(float(r.get("volume") or 0) for r in rows)])
    return bars


async def closed_bars(pool, symbol, timeframe, now_ms, lookback=LOOKBACK_BARS):
    step = TIMEFRAME_MS[timeframe]
    last_minute = now_ms // 60_000 * 60_000 - 60_000         # last fully closed minute
    end = (last_minute + 60_000) // step * step - 60_000      # last minute of the last closed bar
    start = end + 60_000 - lookback * step
    async with pool.acquire() as con:
        doc = await build_market_history(con, symbol, start, end)
    return aggregate_bars(doc.get("candles_1m") or [], step, end)


# ------------------------------------------------------------------ runner

def _qty(capital, leverage, price):
    q = (D(str(capital)) * D(str(leverage)) / D(str(price))).quantize(D("0.000001"), rounding=ROUND_DOWN)
    return q if q > 0 else None


async def _filled(con, account, client_id):
    return await con.fetchval("""SELECT status FROM paper_orders WHERE account=$1 AND client_id=$2""",
                              account, client_id)


async def tick_run(pool, row, now_ms=None, bars_for=None):
    """One decision pass for one ACTIVE run; returns a short status dict."""
    now_ms = int(time.time() * 1000) if now_ms is None else now_ms
    run_id, account = row["run_id"], row["account"]
    spec, frozen, rules = _json(row["spec"]), _json(row["frozen_model"]), _json(row["rules"])
    tag = run_id.hex[:8]
    # Frozen-spec enforcement: the stored spec must still hash to the frozen
    # sha (Math's canonical form) and to the experiment's spec.
    exp_sha = await pool.fetchval("SELECT spec_sha256 FROM research_experiments WHERE experiment_id=$1",
                                  row["experiment_id"])
    if spec_sha(spec) != row["spec_sha256"] or exp_sha != row["spec_sha256"]:
        await stop_run(pool, run_id, "frozen spec mismatch", "HALTED")
        return {"run_id": str(run_id), "state": "HALTED"}
    if now_ms - int(row["started_at"].timestamp() * 1000) > rules["max_days"] * 86_400_000:
        await stop_run(pool, run_id, "max_days reached", "EXPIRED")
        return {"run_id": str(run_id), "state": "EXPIRED"}
    stats = await paper_trading.statistics(pool, account)
    summary = stats["summary"]
    if float(summary["max_drawdown_pct"] or 0.0) >= rules["max_drawdown_fraction"]:
        await stop_run(pool, run_id, "max_drawdown_fraction reached", "STOPPED")
        return {"run_id": str(run_id), "state": "STOPPED"}
    review_due = int(summary["trades"]) >= rules["review_after_trades"]
    step = TIMEFRAME_MS[row["timeframe"]]
    positions = dict(_json(row["positions"]) or {})
    cursor = row["cursor_ms"]
    decisions = orders = skipped = 0
    newest = cursor
    last = None
    peer_symbol = spec["data"].get("peer_symbol")
    for symbol in _json(row["symbols"]) or []:
        bars = await (bars_for or closed_bars)(pool, symbol, row["timeframe"], now_ms)
        if not bars:
            continue
        bar_t = bars[-1][0]
        if cursor is not None and bar_t <= cursor:
            continue
        if cursor is not None:
            skipped += max(0, (bar_t - cursor) // step - 1)
        newest = bar_t if newest is None else max(newest, bar_t)
        peer = None
        if peer_symbol:
            pb = await (bars_for or closed_bars)(pool, peer_symbol, row["timeframe"], now_ms)
            by_t = {b[0]: b[4] for b in pb}
            if not all(b[0] in by_t for b in bars):
                continue
            peer = [by_t[b[0]] for b in bars]
        pos = positions.get(symbol)
        async with pool.acquire() as con:
            if pos is not None:
                state = await _filled(con, account, pos["client_id"])
                held = (await paper_trading.positions_of(con, symbol)).get(account, D(0))
                if state == "WORKING":
                    continue                      # entry not filled yet
                if state != "FILLED" or held == 0:
                    positions.pop(symbol)         # closed by TP/SL (matcher) or cancelled
                    pos = None
        request = {"schema": "math.strategy.forward.v1", "spec": spec, "frozen": frozen, "bars": bars,
                   "position": {"dir": pos["dir"], "entry_t": pos["entry_t"]} if pos else None, "peer": peer}
        try:
            decision = await asyncio.to_thread(_math().strategy_forward_decision, request)
        except ValueError as exc:
            last = {"symbol": symbol, "bar_t": bar_t, "error": str(exc)[:200]}
            continue
        decisions += 1
        last = {"symbol": symbol, "bar_t": bar_t, "action": decision.get("action"),
                "reason": decision.get("reason"), "signal": decision.get("signal"), "regime": decision.get("regime")}
        try:
            if decision["action"] == "ENTER":
                qty = _qty(spec["sizing"]["capital"], decision["leverage"], decision["reference_close"])
                if qty is None:
                    continue
                side = "buy" if decision["dir"] > 0 else "sell"
                cid = f"fw:{tag}:{symbol}:{bar_t}:E"
                body = {"client_id": cid, "symbol": symbol, "side": side, "type": "market", "qty": str(qty)}
                ref = D(str(decision["reference_close"]))
                tp, sl = decision.get("take_profit_bps"), decision.get("stop_loss_bps")
                sgn = 1 if side == "buy" else -1
                if tp:
                    body["tp"] = str((ref * (1 + sgn * D(str(tp)) / 10_000)).quantize(D("0.00000001")))
                if sl:
                    body["sl"] = str((ref * (1 - sgn * D(str(sl)) / 10_000)).quantize(D("0.00000001")))
                await paper_trading.place_order(pool, account, body, at_ms=now_ms, actor=SOURCE, source=SOURCE)
                positions[symbol] = {"dir": int(decision["dir"]), "entry_t": bar_t + step, "client_id": cid}
                orders += 1
            elif decision["action"] == "EXIT":
                await paper_trading.close_position(pool, account, {"client_id": f"fw:{tag}:{symbol}:{bar_t}:X",
                                                                   "symbol": symbol},
                                                   at_ms=now_ms, actor=SOURCE, source=SOURCE)
                positions.pop(symbol, None)
                orders += 1
        except paper_trading.Rejected as exc:
            last = dict(last, rejected=str(exc)[:80])
    # Fenced by status: a run stopped concurrently is not advanced.
    await pool.execute("""UPDATE strategy_forward_runs SET cursor_ms=$2,positions=$3::jsonb,
        decisions=decisions+$4,orders=orders+$5,skipped_bars=skipped_bars+$6,review_due=$7,
        last_decision=COALESCE($8::jsonb,last_decision) WHERE run_id=$1 AND status='ACTIVE'""",
                       run_id, newest, _dumps(positions), decisions, orders, skipped, review_due,
                       _dumps(last) if last else None)
    return {"run_id": str(run_id), "state": "ACTIVE", "decisions": decisions, "orders": orders}


async def run_once(pool, now_ms=None, bars_for=None):
    rows = await pool.fetch("SELECT * FROM strategy_forward_runs WHERE status='ACTIVE' ORDER BY started_at LIMIT $1",
                            MAX_ACTIVE_RUNS)
    out = []
    for row in rows:
        try:
            out.append(await tick_run(pool, row, now_ms, bars_for))
        except Exception:
            log.exception("paper-forward tick failed", extra={"event": "strategy_forward_failed"})
    return out


class StrategyForwardRunner:
    """Control-side paper-forward loop, gated by the fleet runtime gate.

    Paused (any non-ACTIVE state) it reads only ``market_work_allowed``: no
    decision, no order, cursors do not move."""

    def __init__(self, pool, interval=20.0):
        self.pool, self.interval = pool, float(interval)
        self._stop = asyncio.Event()

    def stop(self):
        self._stop.set()

    async def run(self):
        from .runtime_gate import market_work_allowed
        while not self._stop.is_set():
            wait = self.interval
            try:
                if not await market_work_allowed(self.pool):
                    wait = max(self.interval, PAUSED_POLL_SECONDS)
                else:
                    await run_once(self.pool)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("paper-forward loop failed", extra={"event": "strategy_forward_failed"})
            try:
                await asyncio.wait_for(self._stop.wait(), wait)
            except asyncio.TimeoutError:
                pass


def build_router(get_pool, read_auth, operator_auth):
    from fastapi import APIRouter, Body, Header, HTTPException

    router = APIRouter()

    def rid(value):
        try:
            return uuid.UUID(str(value))
        except ValueError:
            raise HTTPException(400, "invalid run id") from None

    @router.get("/forward")
    async def runs(limit: int = 50, x_grid_token: str = Header(default="")):
        read_auth(x_grid_token)
        rows = await get_pool().fetch("SELECT * FROM strategy_forward_runs ORDER BY started_at DESC LIMIT $1",
                                      max(1, min(200, int(limit))))
        return {"runs": [run_view(r) for r in rows], **AUTHORITY}

    @router.get("/forward/{run_id}")
    async def run(run_id: str, x_grid_token: str = Header(default="")):
        read_auth(x_grid_token)
        out = await get_run(get_pool(), rid(run_id))
        if out is None:
            raise HTTPException(404, "UNKNOWN_RUN")
        return out

    @router.post("/experiments/{eid}/forward")
    async def start(eid: str, payload: dict | None = Body(default=None), x_grid_token: str = Header(default="")):
        operator_auth(x_grid_token)
        p = payload or {}
        if set(p) - {"spec_sha256", "rules"}:
            raise HTTPException(400, "unknown field")
        try:
            return await start_run(get_pool(), eid, p.get("spec_sha256"), p.get("rules"), "operator")
        except ForwardRefused as exc:
            raise HTTPException(409, {"error": exc.code, "detail": exc.detail}) from None

    @router.post("/forward/{run_id}/stop")
    async def stop(run_id: str, x_grid_token: str = Header(default="")):
        operator_auth(x_grid_token)
        out = await stop_run(get_pool(), rid(run_id))
        if out is None:
            raise HTTPException(409, "run is not active")
        return out

    return router
