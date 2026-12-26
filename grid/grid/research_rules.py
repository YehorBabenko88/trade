"""Persist and run user research rules on the maintenance pool."""
import asyncio
import hashlib
import json
import logging
from pathlib import Path
import tempfile
from uuid import uuid4

from fastapi import APIRouter, Body, Header, HTTPException

from .market_api import validate_symbol
from .runtime_gate import market_work_allowed
from .strategy_journal import run_math

log = logging.getLogger(__name__)
LOCK = 0x52554C31
SUBMIT_LOCK = 0x52554C32
SCHEMA = ["""CREATE TABLE IF NOT EXISTS research_rule_runs(
  run_id uuid PRIMARY KEY,symbol text NOT NULL,instructions text NOT NULL,rule jsonb NOT NULL,
  fields text[] NOT NULL,status text NOT NULL,created_at timestamptz NOT NULL DEFAULT now(),
  cutoff timestamptz NOT NULL,completed_at timestamptz,result jsonb,error text)""",
  """CREATE INDEX IF NOT EXISTS research_rule_runs_state ON research_rule_runs(status,created_at)""",
  """CREATE TABLE IF NOT EXISTS research_rule_trades(
  run_id uuid NOT NULL REFERENCES research_rule_runs(run_id) ON DELETE CASCADE,
  entry_ms bigint NOT NULL,exit_ms bigint NOT NULL,details jsonb NOT NULL,
  PRIMARY KEY(run_id,entry_ms))"""]


def decode(payload):
    from math_backtest.rule_replay import normalize
    if set(payload) != {'symbol','instructions'}:
        raise HTTPException(400,'symbol and instructions required')
    symbol = payload['symbol']
    if type(symbol) is not str:
        raise HTTPException(400,'symbol required')
    validate_symbol(symbol)
    try:
        rule, fields = normalize(payload['instructions'])
    except (ValueError,TypeError,OverflowError,RecursionError) as exc:
        raise HTTPException(400,str(exc)[:155]) from None
    return symbol,rule,fields


def public(row):
    return {**dict(row), 'rule':json.loads(row['rule']),
            'result':json.loads(row['result']) if row['result'] else None, 'trading_authorized':False}


def build_router(get_pool, read_auth, operator_auth):
    router = APIRouter(prefix='/research-rules')

    @router.post('/preview')
    async def preview(payload: dict = Body(), x_grid_token: str = Header(default='')):
        read_auth(x_grid_token)
        try:
            symbol,rule,fields = decode(payload)
        except HTTPException as exc:
            if exc.status_code != 400:
                raise
            return dict(error=exc.detail)
        return dict(symbol=symbol, rule=rule, fields=fields, trading_authorized=False)

    @router.post('/runs')
    async def submit(payload: dict = Body(), x_grid_token: str = Header(default='')):
        operator_auth(x_grid_token)
        symbol,rule,fields = decode(payload)
        async with get_pool().acquire() as con, con.transaction():
            await con.execute('SELECT pg_advisory_xact_lock($1)', SUBMIT_LOCK)
            if await con.fetchval("SELECT count(*) FROM research_rule_runs WHERE status IN ('queued','running')") >= 8:
                raise HTTPException(409,'Очередь прогонов заполнена')
            row = await con.fetchrow("""INSERT INTO research_rule_runs(run_id,symbol,instructions,rule,fields,status,cutoff)
              VALUES($1,$2,$3,$4::jsonb,$5,'queued',date_trunc('minute',now())-interval '2 minutes') RETURNING *""",
                                     uuid4(),symbol,payload['instructions'],json.dumps(rule),fields)
        return public(row)

    @router.get('/runs')
    async def runs(symbol: str, x_grid_token: str = Header(default='')):
        read_auth(x_grid_token)
        validate_symbol(symbol)
        rows = await get_pool().fetch("SELECT * FROM research_rule_runs WHERE symbol=$1 ORDER BY created_at DESC LIMIT 20",symbol)
        return dict(runs=[public(row) for row in rows])

    @router.get('/trades')
    async def trades(symbol: str, run_id: str, start_ms: int = 0, end_ms: int = 253402300799999,
                     limit: int = 1000, x_grid_token: str = Header(default='')):
        from uuid import UUID
        read_auth(x_grid_token)
        validate_symbol(symbol)
        if not 0 <= start_ms < end_ms <= 253402300799999 or not 1 <= limit <= 1000:
            raise HTTPException(400,'invalid trade range')
        try:
            ident = UUID(run_id)
        except ValueError:
            raise HTTPException(400,'invalid run_id') from None
        rows = await get_pool().fetch("""SELECT t.entry_ms,t.details FROM research_rule_trades t JOIN research_rule_runs r USING(run_id)
          WHERE r.run_id=$1 AND r.symbol=$2 AND t.entry_ms<$4 AND (t.entry_ms >= $3 OR t.exit_ms >= $3)
          ORDER BY t.entry_ms DESC LIMIT $5""",ident,symbol,start_ms,end_ms,limit+1)
        return dict(trades=[dict(id=str(row['entry_ms']), **json.loads(row['details'])) for row in rows[:limit]],
                    truncated=len(rows)>limit)
    return router


def export_sql(fields):
    tape = any(f in fields for f in ('delta_1m','delta_5m','delta_5m_prev','trade_count','poc'))
    book = any(f in fields for f in ('book_imbalance','book_spread'))
    trade_select = 'c.delta,c.trade_count,c.poc_price' if tape else 'NULL,NULL,NULL'
    book_select = 'b.imb_01_close,b.spread_close' if book else 'NULL,NULL'
    trade_join = '' if not tape else """LEFT JOIN candles_1m c ON c.symbol=k.symbol AND c.ts=k.ts
      AND EXISTS(SELECT 1 FROM archive_compaction_manifests m WHERE m.symbol=k.symbol
        AND m.archive_date=(k.ts AT TIME ZONE 'UTC')::date AND m.status IN ('VERIFIED','COMPACTED'))"""
    book_join = 'LEFT JOIN orderbook_minute_1m b ON b.symbol=k.symbol AND b.ts=k.ts' if book else ''
    return f"""SELECT (extract(epoch FROM k.ts)*1000)::bigint,k.open,k.high,k.low,k.close,k.volume,
      {trade_select},{book_select} FROM ohlcv_1m k {trade_join} {book_join}
      WHERE k.symbol=$1 AND k.ts<$2 ORDER BY k.ts"""


def file_digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream,'sha256').hexdigest()


def trade_rows(path, run_id):
    with path.open(encoding='utf-8') as stream:
        for line in stream:
            trade = json.loads(line)
            yield run_id,trade['entry_ms'],trade['exit_ms'],line


async def process(con, row):
    with tempfile.TemporaryDirectory(prefix='research-rules-') as name:
        root = Path(name)
        data = root/'minutes.csv'
        (root/'instructions.txt').write_text(row['instructions'],encoding='utf-8')
        await con.copy_from_query(export_sql(row['fields']),row['symbol'],row['cutoff'],output=str(data),format='csv')
        result = await run_math('journal-rule-replay',root)
        result['data_sha256'] = await asyncio.to_thread(file_digest,data)
        result['model'] = 'smc-mtf-v1' if result.get('smc') is not None else 'minute-rules-v1'
        async with con.transaction():
            await con.copy_records_to_table('research_rule_trades',records=trade_rows(root/'rule_trades.jsonl',row['run_id']),
                                            columns=('run_id','entry_ms','exit_ms','details'))
            await con.execute("""UPDATE research_rule_runs SET status='done',result=$2::jsonb,completed_at=now()
              WHERE run_id=$1""",row['run_id'],json.dumps(result,allow_nan=False))


async def worker(pool):
    while True:
        try:
            if await market_work_allowed(pool):
                async with pool.acquire() as con:
                    if await con.fetchval('SELECT pg_try_advisory_lock($1)',LOCK):
                        try:
                            # Sole owner. A previously interrupted transaction left no trade rows.
                            row = await con.fetchrow("""UPDATE research_rule_runs SET status='running' WHERE run_id=(
                              SELECT run_id FROM research_rule_runs WHERE status IN ('queued','running')
                              ORDER BY created_at LIMIT 1) RETURNING *""")
                            if row:
                                try:
                                    await process(con,row)
                                except Exception as exc:
                                    log.exception('rule replay failed')
                                    await con.execute("UPDATE research_rule_runs SET status='failed',error=$2 WHERE run_id=$1",
                                                      row['run_id'],type(exc).__name__)
                        finally:
                            await con.execute('SELECT pg_advisory_unlock($1)',LOCK)
        except Exception:
            log.exception('rule replay queue unavailable')
        await asyncio.sleep(4)
