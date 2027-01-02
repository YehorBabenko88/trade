"""The trade journal walks the stored history once, resumes exactly and waits for missing minutes."""
import asyncio
import json
import math
import os
import random
from datetime import datetime, timedelta, timezone

import pytest

from grid.level_reactions import reactions
from fastapi import HTTPException

from grid.strategy_journal import DENSITY, HARVEST, HOUR_MS, POC, SCALP, STRATEGY, StrategyJournal, build_router, hourly_context
from tests.test_history_analysis import env  # noqa: F401  (disposable schema)

T0 = datetime(2024, 3, 1, tzinfo=timezone.utc)
SYMBOL = "BTCUSDT"
KEY = STRATEGY[0], SYMBOL


def test_hourly_context_is_known_only_when_the_next_hour_starts():
    def row(hour, funding=None, oi=None):
        return {"hour": hour * HOUR_MS, "funding_rate": funding, "open_interest": oi, "premium_index": None,
                "long_short_ratio": None}
    out = hourly_context([row(0, .01, 100.0), row(24, None, 110.0)], [{"hour": 0, "taker_imbalance_1h": .2}])
    assert out["funding_rate"] == [[h * HOUR_MS, .01] for h in range(1, 10)]  # expires after nine hours
    assert out["oi_change_24h"] == [[25 * HOUR_MS, pytest.approx(.1)]]
    assert out["taker_imbalance_1h"] == [[HOUR_MS, .2]]
    assert hourly_context([], []) == {}


def test_reactions_treat_a_week_as_one_observation():
    rows = [{"event_type": "REJECTION", "timeframe": "1H", "n": 10, "total": 10.0 * x, "wins": 6} for x in (1, 2, 3)]
    r, = reactions(rows)
    assert (r["events"], r["weeks"], r["mean_bps"], r["covers_fees"]) == (30, 3, 2.0, False)
    assert r["t"] == pytest.approx(2 * math.sqrt(3))


def test_scalp_progress_includes_days_without_both_inputs(env):
    loop, pool = env

    async def go():
        first = T0.date()
        await pool.executemany("""INSERT INTO orderbook_archive_days(strategy_id,strategy_version,symbol,day,status,priority)
          VALUES($1,$2,$3,$4,$5,1)""", [(*DENSITY, SYMBOL, first, "done"),
                                     (*DENSITY, SYMBOL, first + timedelta(days=1), "pending"),
                                     (*SCALP, SYMBOL, first, "done")])
        endpoint = next(r.endpoint for r in build_router(lambda: pool, lambda t: None).routes
                        if r.path.endswith("strategy-journal"))
        result = await endpoint(SYMBOL, SCALP[0], "")
        assert result["status"] == "WAITING_INPUT"
        assert {k: result["days"][k] for k in ("done", "ready", "total", "awaiting_inputs")} == {
            "done": 1, "ready": 1, "total": 2, "awaiting_inputs": 1,
        }

    loop.run_until_complete(go())


def candles(n):
    rng, price, out = random.Random(5), 30_000.0, []
    for i in range(n):
        c = price * math.exp(rng.gauss(0, .0015))
        out.append((SYMBOL, T0 + timedelta(minutes=i), price, max(price, c) * 1.0003, min(price, c) * .9997, c, 1, 1))
        price = c
    return out


async def store(pool, rows):
    await pool.executemany("""INSERT INTO ohlcv_1m(symbol,ts,open,high,low,close,volume,turnover)
      VALUES($1,$2,$3,$4,$5,$6,$7,$8)""", rows)


async def trades(pool):
    return [tuple(r) for r in await pool.fetch("""SELECT variant,level_id,entry_ts,entry_price,exit_ts,exit_price,
      exit_reason,net_pnl FROM strategy_journal_trades ORDER BY 1,3,2""")]


def test_journal_resumes_exactly_waits_for_gaps_and_reports(env):
    pytest.importorskip("math_backtest.journal")
    loop, pool = env
    rows = candles(6000)
    now = rows[-1][1] + timedelta(minutes=2)
    last = rows[-1][1]

    async def go():
        # nothing starts while older candles may still arrive
        journal = StrategyJournal(pool, step_minutes=1500, lock_key=int.from_bytes(os.urandom(4), "big"), strategies=[STRATEGY])
        await store(pool, rows[:4000] + rows[4001:])
        assert await journal.run_once(now) == {}
        await pool.execute("""INSERT INTO market_backfill_state(symbol,timeframe,status) VALUES($1,'1','done')""", SYMBOL)
        done = [(await journal.run_once(now))[KEY] for _ in range(4)]
        assert done == [1500, 1500, 1000, 0]  # stops before the missing minute
        state = await pool.fetchrow("SELECT status,waiting_for,through FROM strategy_journal_state")
        assert state["status"] == "MISSING_MINUTE" and state["waiting_for"] == rows[4000][1]
        await store(pool, [rows[4000]])
        assert [(await journal.run_once(now))[KEY] for _ in range(3)] == [1500, 500, 0]
        state = await pool.fetchrow("SELECT status,through,minutes FROM strategy_journal_state")
        assert tuple(state) == ("CURRENT", last, 6000)
        resumed = await trades(pool)

        # the same history in one step gives the same trades
        await pool.execute("TRUNCATE strategy_journal_state,strategy_journal_trades,strategy_journal_reports")
        whole = StrategyJournal(pool, step_minutes=10_000, lock_key=journal.lock_key, strategies=[STRATEGY])
        assert (await whole.run_once(now))[KEY] == 6000
        # the pass that catches up already searches: a live symbol never has a pass without new minutes
        assert await pool.fetchval("SELECT count(*) FROM strategy_journal_reports") == 1
        assert await pool.fetchval("SELECT status FROM strategy_journal_state") == "CURRENT"
        assert (await whole.run_once(now))[KEY] == 0
        assert await trades(pool) == resumed and len(resumed) > 300
        assert any(r[4] is None for r in resumed) and any(r[6] == "TP" for r in resumed)

        assert await pool.fetchval("SELECT count(*) FROM strategy_journal_reports") == 1
        routes = {r.path.rsplit("strategy-journal", 1)[1]: r.endpoint for r in build_router(lambda: pool, lambda t: None).routes}
        summary = await routes[""](SYMBOL, STRATEGY[0], "")
        closed = [r for r in resumed if r[4] is not None]
        assert sum(v["trades"] for v in summary["variants"]) == len(closed)
        assert sum(v["net_pnl"] for v in summary["variants"]) == pytest.approx(sum(r[7] for r in closed))
        page = await routes["/trades"](SYMBOL, "BASE", None, None, 5, STRATEGY[0], "")
        assert page["truncated"] and len(page["trades"]) == 5 and page["trading_authorized"] is False
        stats = await routes["/stats"](SYMBOL, "BASE", STRATEGY[0], "")
        assert 0 < len(stats["equity"]) <= 160
        assert stats["net_pnl"] == pytest.approx(stats["equity"][-1][1])
        assert stats["max_drawdown"] >= 0 and sum(stats["exit_reasons"].values()) == stats["trades"]
        assert (await routes["/patterns"](SYMBOL, STRATEGY[0], ""))["report"]["trades"] == len(closed)
    loop.run_until_complete(go())


def test_both_strategies_are_walked_and_kept_apart(env):
    pytest.importorskip("math_backtest.volatility_harvest")
    loop, pool = env
    rows = candles(3000)
    now = rows[-1][1] + timedelta(minutes=2)

    async def go():
        await store(pool, rows)
        await pool.execute("""INSERT INTO market_backfill_state(symbol,timeframe,status) VALUES($1,'1','done')""", SYMBOL)
        strategies = (STRATEGY, HARVEST)
        journal = StrategyJournal(pool, lock_key=int.from_bytes(os.urandom(4), "big"), strategies=strategies)
        assert await journal.run_once(now) == {(s[0], SYMBOL): 3000 for s in strategies}
        counts = {r["strategy_id"]: r["n"] for r in await pool.fetch(
            "SELECT strategy_id,count(*) AS n FROM strategy_journal_trades GROUP BY 1")}
        assert set(counts) == {s[0] for s in strategies} and min(counts.values()) > 50
        routes = {r.path.rsplit("strategy-journal", 1)[1]: r.endpoint for r in build_router(lambda: pool, lambda t: None).routes}
        for name, n in counts.items():
            d = await routes[""](SYMBOL, name, "")
            assert d["strategy_id"] == name and sum(v["trades"] + v["open"] for v in d["variants"]) == n
        page = await routes["/trades"](SYMBOL, "GRID_S025_N3", None, None, 5, HARVEST[0], "")
        assert page["trades"] and page["strategy_id"] == HARVEST[0]
        assert (await routes["/patterns"](SYMBOL, HARVEST[0], ""))["report"]["trades"] > 0
        with pytest.raises(HTTPException):
            await routes[""](SYMBOL, "other", "")
    loop.run_until_complete(go())


def test_poc_walk_uses_only_trade_archive_and_stops_before_pending_day(env):
    from tests.test_history_analysis import DAY1, at, seed_day

    loop, pool = env

    async def go():
        await seed_day(pool, DAY1)
        await pool.execute("INSERT INTO trade_archive_discovery(symbol,status) VALUES($1,'done')", SYMBOL)
        next_day = DAY1 + timedelta(days=1)
        await seed_day(pool, next_day, archive="queued")
        # A known minute with enough distance to the prior POC, then a later return.
        await pool.execute("""UPDATE candles_1m SET open=103,high=103.1,low=100,close=100,poc_price=103,
                             buy_volume=90,sell_volume=10,delta=80 WHERE symbol=$1 AND ts=$2""", SYMBOL, at(DAY1))
        await pool.execute("""UPDATE candles_1m SET open=100,high=100.4,low=99.9,close=100.1,poc_price=100
                             WHERE symbol=$1 AND ts=$2""", SYMBOL, at(DAY1, 1))
        await pool.execute("""UPDATE candles_1m SET open=100.1,high=103.1,low=100,close=102.5,poc_price=103
                             WHERE symbol=$1 AND ts=$2""", SYMBOL, at(DAY1, 2))
        journal = StrategyJournal(pool)
        assert await journal.step(POC, SYMBOL, at(next_day) + timedelta(days=2)) == 1440
        assert await journal.step(POC, SYMBOL, at(next_day) + timedelta(days=2)) == 0
        state = await pool.fetchrow("SELECT through,waiting_for,status FROM strategy_journal_state WHERE strategy_id=$1", POC[0])
        assert (state["through"], state["waiting_for"], state["status"]) == (
            at(DAY1, 1439), at(next_day), "WAITING_ARCHIVE")
        rows = await pool.fetch("""SELECT net_pnl,notional,level_type FROM strategy_journal_trades
          WHERE strategy_id=$1 AND exit_reason='TP' AND entry_ts=$2""", POC[0], at(DAY1, 1))
        assert len(rows) == 2 and all(r["level_type"] == "POC" and r["net_pnl"] / r["notional"] >= .01 for r in rows)

    loop.run_until_complete(go())


def test_published_audit_trades_are_served(env):
    """The strategy audit writes finished trades and one state row; nothing walks that strategy."""
    loop, pool = env

    async def go():
        await pool.execute("""INSERT INTO strategy_journal_state(strategy_id,strategy_version,symbol,first_ts,through,minutes,status)
          VALUES('strategy_audit','1.0','BTCUSDT',$1,$1,5,'CURRENT')""", datetime(2026, 1, 1, tzinfo=timezone.utc))
        await pool.execute("""INSERT INTO strategy_journal_trades(strategy_id,strategy_version,symbol,variant,level_id,timeframe,
          level_type,level_price,level_start,direction,entry_ts,entry_price,notional,take_profit,stop_loss,exit_ts,exit_price,
          exit_reason,gross_pnl,fees,net_pnl) VALUES('strategy_audit','1.0','BTCUSDT','CROWD_CONTRA_WF',7,'1m','AUDIT',100,$1,
          'LONG',$1,100,100,101.2,99,$1,101.2,'TP',1.2,.1,1.1)""", datetime(2026, 1, 1, tzinfo=timezone.utc))
        ends = {r.path.rsplit("strategy-journal", 1)[1]: r.endpoint for r in build_router(lambda: pool, lambda t: None).routes}
        s = await ends[""]("BTCUSDT", "strategy_audit", "")
        assert (s["status"], s["variants"][0]["variant"], round(s["variants"][0]["net_bps"])) == ("CURRENT", "CROWD_CONTRA_WF", 110)
        assert s["trading_authorized"] is False
        t = await ends["/trades"]("BTCUSDT", "CROWD_CONTRA_WF", None, None, 10, "strategy_audit", "")
        assert t["trades"][0]["exit_reason"] == "TP"
        assert (await ends["/patterns"]("BTCUSDT", "strategy_audit", ""))["report"] is None
    loop.run_until_complete(go())


def test_replay_overlap_restores_old_open_and_later_exiting_positions(env):
    loop,pool=env
    async def go():
        # All entries precede the replay window. One is closed before it,
        # one closes after it, and one remains open. Another variant is private
        # to its own replay and must never leak into this one.
        for i,exit_minute,variant in [(1,5,'REPLAY'),(2,30,'REPLAY'),(3,None,'REPLAY'),(4,None,'OTHER')]:
            await pool.execute("""INSERT INTO strategy_journal_trades(strategy_id,strategy_version,symbol,variant,
              level_id,timeframe,level_type,level_price,level_start,direction,entry_ts,entry_price,notional,
              take_profit,stop_loss,exit_ts,exit_price,exit_reason,gross_pnl,fees,net_pnl)
              VALUES('strategy_audit','1.0','BTCUSDT',$1,$2,'1m','AUDIT',100,$3,'LONG',$3,100,100,
              102,99,$4,$5,$6,$7,$8,$9)""",variant,i,T0,
              T0+timedelta(minutes=exit_minute) if exit_minute is not None else None,
              102 if exit_minute is not None else None,'TP' if exit_minute is not None else None,
              2 if exit_minute is not None else None,.1 if exit_minute is not None else None,
              1.9 if exit_minute is not None else None)
        ask=next(r.endpoint for r in build_router(lambda:pool,lambda t:None).routes if r.path.endswith('/trades'))
        lo=int((T0+timedelta(minutes=10)).timestamp()*1000)
        hi=int((T0+timedelta(minutes=20)).timestamp()*1000)
        assert (await ask('BTCUSDT','REPLAY',lo,hi,200,'strategy_audit',''))['trades']==[]
        d=await ask('BTCUSDT','REPLAY',lo,hi,200,'strategy_audit','',overlap=True)
        assert {t['level_id'] for t in d['trades']}=={2,3}
        assert not d['truncated'] and not d['trading_authorized']
    loop.run_until_complete(go())


def test_simultaneous_summaries_read_the_journal_once(monkeypatch):
    from grid import strategy_journal
    reads, minutes, kept = [], [5], {}

    class Con:
        async def execute(self, sql):
            assert sql == "SET LOCAL random_page_cost=1.1"

        def transaction(self, readonly):
            return self

        async def fetch(self, sql, *args, timeout):
            reads.append(args)
            await asyncio.sleep(.05)
            return []

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    class Pool:
        def acquire(self):
            return Con()

        async def execute(self, sql, *args):
            kept[args[:3]] = {"mark": args[3], "variants": args[4]}

        async def fetchrow(self, sql, *args):
            if sql == strategy_journal.KEPT_SQL:
                return kept.get(args)
            return dict.fromkeys(("first_ts", "through", "waiting_for", "updated_at")) | {"minutes": minutes[0], "status": "CURRENT"}

    async def go():
        pool = Pool()
        ask = next(r.endpoint for r in build_router(lambda: pool, lambda t: None).routes if r.path.endswith("strategy-journal"))
        with pytest.raises(asyncio.TimeoutError):                        # the client gives up, the computation goes on
            await asyncio.wait_for(ask("BTCUSDT", STRATEGY[0], ""), .01)
        answers = await asyncio.gather(*(ask("BTCUSDT", STRATEGY[0], "") for _ in range(5)))
        assert len(reads) == 1 and all(a["variants"] == [] for a in answers)
        monkeypatch.setattr(strategy_journal, "SUMMARY_SECONDS", -1)
        minutes[0] = 6
        for _ in range(3):                                               # old totals at once, one refresh behind them
            await asyncio.wait_for(ask("BTCUSDT", STRATEGY[0], ""), .03)
        await asyncio.sleep(.1)
        assert len(reads) == 2
        await ask("BTCUSDT", STRATEGY[0], "")
        await asyncio.sleep(.1)
        assert len(reads) == 2                                           # nothing new to compute
        again = next(r.endpoint for r in build_router(lambda: pool, lambda t: None).routes if r.path.endswith("strategy-journal"))
        await again("BTCUSDT", STRATEGY[0], "")                          # a restarted Grid knows what was counted
        await asyncio.sleep(.1)
        assert len(reads) == 2
        minutes[0] = 7
        await asyncio.wait_for(again("BTCUSDT", STRATEGY[0], ""), .03)   # and counts behind the answer when the journal has grown
        await asyncio.sleep(.1)
        assert len(reads) == 3

    asyncio.run(go())


def test_a_new_publication_on_the_same_minutes_is_noticed(monkeypatch):
    """The hypothesis engine adds rounds without new minutes; journals that are walked change with their minutes only."""
    from grid import strategy_journal
    reads, changed, kept = [], [datetime(2026, 1, 1, tzinfo=timezone.utc)], {}

    class Con:
        async def execute(self, sql):
            pass

        def transaction(self, readonly):
            return self

        async def fetch(self, sql, symbol, name, version, timeout):
            reads.append(name)
            return []

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    class Pool:
        def acquire(self):
            return Con()

        async def execute(self, sql, *args):
            kept[args[:3]] = {"mark": args[3], "variants": args[4]}

        async def fetchrow(self, sql, *args):
            if sql == strategy_journal.KEPT_SQL:
                return kept.get(args)
            return dict.fromkeys(("first_ts", "through", "waiting_for")) | {"minutes": 5, "status": "CURRENT", "updated_at": changed[0]}

    async def go():
        pool = Pool()
        ask = next(r.endpoint for r in build_router(lambda: pool, lambda t: None).routes if r.path.endswith("strategy-journal"))
        monkeypatch.setattr(strategy_journal, "SUMMARY_SECONDS", -1)
        for step in range(2):
            changed[0] += timedelta(minutes=step)
            for name in ("math_hypotheses", STRATEGY[0]):
                for _ in range(2):
                    await ask("BTCUSDT", name, "")
                    await asyncio.sleep(.01)
        assert reads.count("math_hypotheses") == 2 and reads.count(STRATEGY[0]) == 1
    asyncio.run(go())


def test_records_of_all_strategies_and_models(env):
    loop, pool = env

    async def go():
        wf = {"trades": 9, "net_bps": 5, "net_ci": [-1, 11]}
        rows = [("smart_money", "1.0", "SMC_1H_OB", "*", {"verdict": "убыточна", "walk_forward": wf, "holdout": {"trades": 2, "net_bps": -3}}),
                ("smart_money", "1.0", "SMC_1H_OB", "touch/2r", {"trades": 1}),
                ("smart_money", "1.0", "SMC_4H_OB", "*", {"verdict": "мало данных", "walk_forward": {"net_ci": [50, 60]}}),
                ("smart_money", "0.9", "OLD", "*", {"verdict": "убыточна"}),
                ("grid_baskets", "1.0", "GRID_L", "*", {"verdict": "преимущество не доказано", "walk_forward": {"year_pct": 4, "year_ci": [1, 7]}, "holdout": {"year_pct": -2}}),
                ("math_hypotheses", "1.0", "ENGINE", "*", {"verdict": "карта движка"})]
        for sid, version, name, config, metrics in rows:
            await pool.execute("INSERT INTO strategy_config_stats(strategy_id,strategy_version,symbol,name,config,metrics) VALUES($1,$2,'BTCUSDT',$3,$4,$5::jsonb)",
                               sid, version, name, config, json.dumps(metrics))
        ends = {r.path.rsplit("strategy-journal", 1)[1]: r.endpoint for r in build_router(lambda: pool, lambda t: None).routes}
        d = await ends["/records"]("BTCUSDT", "")
        assert d["trading_authorized"] is False and d["models"] == [] and "strategy_id" not in d
        grid, smart = d["journals"]
        assert (grid["unit"], grid["best"][0]["value"], grid["best"][0]["sealed"]) == ("year_pct", 4, -2)
        assert smart["total"] == 2 and smart["verdicts"] == {"убыточна": 1, "мало данных": 1}
        assert [(b["name"], b["low"], b["sealed"]) for b in smart["best"]] == [("SMC_1H_OB", -1, -3)]
        assert (await ends["/configs"]("BTCUSDT", "ENGINE", "math_hypotheses", ""))["record"]["verdict"] == "карта движка"
    loop.run_until_complete(go())
