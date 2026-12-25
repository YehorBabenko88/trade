import asyncpg, json, logging
from .config import settings
log=logging.getLogger("db")

from .event_clock import validate_event_milliseconds

INSERT_EVENT="""INSERT INTO market_events(symbol,event_ts,event_type,payload)
    VALUES($1,to_timestamp($2::bigint/1000)+($2::bigint%1000)*interval '1 millisecond',$3,$4::jsonb)
    ON CONFLICT DO NOTHING"""

class Database:
    def __init__(self): self.pool=None
    async def connect(self):
        self.pool=await asyncpg.create_pool(settings.postgres_dsn,min_size=1,max_size=10,command_timeout=30)
    async def ensure_schema(self):
        async with self.pool.acquire() as c:
            await c.execute("""
            CREATE TABLE IF NOT EXISTS schema_migrations(
              version bigint PRIMARY KEY, name text NOT NULL, applied_at timestamptz NOT NULL DEFAULT now()
            );
            -- Created only when missing: CREATE INDEX IF NOT EXISTS takes a SHARE lock
            -- even when the index exists, and every process runs this at start.
            -- Identity is the payload's md5, not the payload: a btree entry over a
            -- large JSONB batch exceeds the index row limit and the insert fails.
            DO $me$ BEGIN
              IF to_regclass('market_events') IS NULL THEN
                CREATE TABLE market_events(
                  id bigserial PRIMARY KEY,
                  symbol text NOT NULL,
                  event_ts timestamptz NOT NULL,
                  event_type text NOT NULL,
                  source text NOT NULL DEFAULT 'bybit',
                  payload jsonb NOT NULL,
                  ingest_ts timestamptz NOT NULL DEFAULT now()
                );
                CREATE UNIQUE INDEX market_events_identity_idx
                  ON market_events(symbol,event_ts,event_type,md5(payload::text));
                CREATE INDEX market_events_symbol_ts_idx ON market_events(symbol,event_ts DESC);
              END IF;
            END $me$;

            CREATE TABLE IF NOT EXISTS candles_1m(
              symbol text NOT NULL, ts timestamptz NOT NULL,
              open numeric, high numeric, low numeric, close numeric,
              buy_volume numeric, sell_volume numeric, delta numeric,
              trade_count integer, poc_price numeric,
              extra jsonb NOT NULL DEFAULT '{}'::jsonb,
              PRIMARY KEY(symbol,ts)
            );

            CREATE TABLE IF NOT EXISTS footprint_1m(
              symbol text NOT NULL, ts timestamptz NOT NULL, price numeric NOT NULL,
              buy_volume numeric, sell_volume numeric, delta numeric, volume numeric,
              buy_count integer, sell_count integer,
              extra jsonb NOT NULL DEFAULT '{}'::jsonb,
              PRIMARY KEY(symbol,ts,price)
            );

            CREATE TABLE IF NOT EXISTS orderbook_snapshots(
              symbol text NOT NULL, ts timestamptz NOT NULL,
              best_bid numeric, best_ask numeric, spread numeric,
              bid_depth numeric, ask_depth numeric, imbalance numeric,
              walls jsonb NOT NULL DEFAULT '[]'::jsonb,
              book jsonb NOT NULL DEFAULT '{}'::jsonb,
              extra jsonb NOT NULL DEFAULT '{}'::jsonb,
              PRIMARY KEY(symbol,ts)
            );

            CREATE TABLE IF NOT EXISTS derivatives_metrics(
              symbol text NOT NULL, ts timestamptz NOT NULL,
              open_interest numeric, funding_rate numeric, mark_price numeric,
              index_price numeric, basis numeric,
              extra jsonb NOT NULL DEFAULT '{}'::jsonb,
              PRIMARY KEY(symbol,ts)
            );
            """)
    async def insert_event(self,symbol,event_ts,event_type,payload):
        event_ts=validate_event_milliseconds(event_ts)
        async with self.pool.acquire() as c:
            await c.execute(INSERT_EVENT,symbol,event_ts,event_type,json.dumps(payload))

    async def insert_events(self,events):
        rows=[(symbol,validate_event_milliseconds(event_ts),event_type,json.dumps(payload))
              for symbol,event_ts,event_type,payload in events]
        async with self.pool.acquire() as c:
            async with c.transaction():
                await c.executemany(INSERT_EVENT,rows)
