import asyncio, logging
from decimal import Decimal
from .db import add_missing_columns
log=logging.getLogger("instrument_lifecycle")

INSTRUMENT_COLUMNS = (
    "ALTER TABLE instruments ADD COLUMN IF NOT EXISTS missing_since timestamptz",
    "ALTER TABLE instruments ADD COLUMN IF NOT EXISTS missing_confirmations integer NOT NULL DEFAULT 0",
)


async def ensure_instrument_schema(pool):
    async with pool.acquire() as c:
        await c.execute("""
        CREATE TABLE IF NOT EXISTS instruments(
          symbol text PRIMARY KEY,
          contract_type text,
          status text NOT NULL,
          tick_size numeric,
          first_seen timestamptz NOT NULL DEFAULT now(),
          last_seen timestamptz NOT NULL DEFAULT now(),
          retired_at timestamptz,
          missing_since timestamptz,
          missing_confirmations integer NOT NULL DEFAULT 0,
          metadata jsonb NOT NULL DEFAULT '{}'::jsonb
        );""")
        # Every PC's backfill claim reads instruments: no lock queue at each start.
        await add_missing_columns(c, INSTRUMENT_COLUMNS)

class UniverseSnapshotError(RuntimeError):
    """Discovery snapshot is too small to be trusted for delisting decisions."""


def check_universe_snapshot(active_count,snapshot_count,*,minimum_snapshot_ratio=0.5):
    """Refuse an empty or suspiciously shrunk exchange universe (no mass delist).

    Ported from donor strattester marketdata/universe_sync.UniverseSynchronizer.
    """
    active_count=int(active_count);snapshot_count=int(snapshot_count)
    if active_count<=0:return
    if snapshot_count<=0:
        raise UniverseSnapshotError("exchange returned an empty instrument universe; refusing mass delist")
    if snapshot_count/active_count<float(minimum_snapshot_ratio):
        raise UniverseSnapshotError(
            f"exchange instrument universe shrank suspiciously: {active_count} -> {snapshot_count}; refusing mass delist")


async def reconcile_instruments(pool,current,*,retire_confirmations=3,minimum_snapshot_ratio=0.5):
    """Reconcile a successful complete discovery snapshot.

    Missing once is not delisting. A symbol is retired only after repeated
    successful snapshots omit it; historical data is retained. An empty or
    suspiciously shrunk snapshot is refused before any write.
    """
    current_map={}
    for x in current:
        sym=x["symbol"]
        if sym in current_map:
            raise ValueError("duplicate instrument symbol in discovery snapshot")
        current_map[sym]=x
    async with pool.acquire() as c:
        rows=await c.fetch("SELECT symbol,status FROM instruments")
        known={r["symbol"]:r["status"] for r in rows}
        check_universe_snapshot(sum(1 for status in known.values() if status=="Trading"),len(current_map),
                                minimum_snapshot_ratio=minimum_snapshot_ratio)
        added=[]
        for sym,x in current_map.items():
            # A float bound to a numeric column is stored digit for digit: 0.1 became 0.1000000000000000055511151231...
            tick=x.get("tick_size")
            if isinstance(tick,float): tick=Decimal(str(tick))
            if sym not in known: added.append(sym)
            await c.execute("""INSERT INTO instruments(symbol,contract_type,status,tick_size,metadata)
              VALUES($1,$2,'Trading',$3,$4::jsonb)
              ON CONFLICT(symbol) DO UPDATE SET
                contract_type=EXCLUDED.contract_type,status='Trading',tick_size=EXCLUDED.tick_size,
                last_seen=now(),retired_at=NULL,missing_since=NULL,missing_confirmations=0,
                metadata=EXCLUDED.metadata""",
                sym,x.get("contract_type"),tick,__import__("json").dumps(x))
        missing=[sym for sym,status in known.items() if status=="Trading" and sym not in current_map]
        retired=[]
        for sym in missing:
            row=await c.fetchrow("""UPDATE instruments SET
              missing_since=COALESCE(missing_since,now()),
              missing_confirmations=missing_confirmations+1
              WHERE symbol=$1 AND status='Trading'
              RETURNING missing_confirmations""",sym)
            if row and int(row["missing_confirmations"])>=max(1,int(retire_confirmations)):
                await c.execute("""UPDATE instruments SET status='Retired',retired_at=now()
                  WHERE symbol=$1 AND status='Trading'""",sym)
                retired.append(sym)
                # A reboot must not resurrect endless historical retries for a delisted symbol.
                try:
                    await c.execute("""UPDATE market_backfill_state SET status='retired',
                      last_error='instrument retired during discovery reconciliation',updated_at=now()
                      WHERE symbol=$1 AND status IN ('queued','retry','running')""",sym)
                except Exception:
                    log.exception("failed to retire symbol backfill",extra={"event":"retired_backfill","symbol":sym})
        return added,retired

async def purge_retired(pool,grace_days=30):
    """Physical deletion only after grace period and no active/running strategy job references the symbol."""
    async with pool.acquire() as c:
        rows=await c.fetch("""SELECT symbol FROM instruments
          WHERE status='Retired' AND retired_at < now()-($1::int*interval '1 day')""",grace_days)
        purged=[]
        for r in rows:
            sym=r["symbol"]
            busy=await c.fetchval("""SELECT EXISTS(
              SELECT 1 FROM strategy_jobs
              WHERE status IN ('queued','running') AND symbols ? $1
            )""",sym)
            if busy: continue
            # Raw/derived market data can now be removed; simulation results remain for research.
            for table,tscol in (
                ("market_events","event_ts"),("orderbook_snapshots","ts"),
                ("derivatives_metrics","ts"),("footprint_1m","ts"),("candles_1m","ts")
            ):
                try:
                    await c.execute(f"DELETE FROM {table} WHERE symbol=$1",sym)
                except Exception:
                    log.exception("retired symbol purge failed",extra={"event":"retired_purge","symbol":sym})
                    raise
            await c.execute("DELETE FROM instruments WHERE symbol=$1",sym)
            purged.append(sym)
        return purged
