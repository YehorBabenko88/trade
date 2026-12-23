import math
from dataclasses import dataclass

INSTALLING="INSTALLING"
DB_READY="DB_READY"
DISCOVERING="DISCOVERING"
COLLECTING="COLLECTING"
WARMING="WARMING"
RESEARCH_READY="RESEARCH_READY"

@dataclass(frozen=True)
class ColdStartPolicy:
    min_candles_per_symbol:int=1440
    min_feature_rows_per_symbol:int=720
    min_symbols:int=1
    min_poc_events:int=20
    min_level_events:int=20

def _limit(threshold):
    # count(*) of at most max(threshold,0) rows is >= threshold iff the full count is.
    return max(math.ceil(threshold),0)

async def readiness(pool,policy=ColdStartPolicy()):
    tables=await pool.fetch("""SELECT table_name FROM information_schema.tables
      WHERE table_schema='public'""")
    names={r["table_name"] for r in tables}
    required={"ohlcv_1m","candles_1m","market_features_1m","poc_lifecycle","level_events"}
    if not required.issubset(names):
        return {"state":DB_READY,"ready":False,"reason":"schema_incomplete"}

    # Every gate below is a minimum, so each count is a bounded probe that stops
    # at its threshold (LIMIT n) instead of counting the whole table. Readiness
    # is unchanged; poc_events/level_events report min(actual, threshold).
    # Symbols come from a loose index scan of ohlcv_1m's (symbol,ts) key.
    rows=await pool.fetch("""WITH RECURSIVE s AS (
      (SELECT symbol FROM ohlcv_1m ORDER BY symbol LIMIT 1)
      UNION ALL
      SELECT (SELECT c.symbol FROM ohlcv_1m c WHERE c.symbol>s.symbol ORDER BY c.symbol LIMIT 1)
      FROM s WHERE s.symbol IS NOT NULL)
      SELECT s.symbol,
        (SELECT count(*) FROM (SELECT 1 FROM ohlcv_1m c WHERE c.symbol=s.symbol LIMIT $1) x) candles,
        (SELECT count(*) FROM (SELECT 1 FROM market_features_1m f WHERE f.symbol=s.symbol LIMIT $2) x) features
      FROM s WHERE s.symbol IS NOT NULL""",
      _limit(policy.min_candles_per_symbol),_limit(policy.min_feature_rows_per_symbol))
    symbols=len(rows)
    if not symbols:
        return {"state":COLLECTING,"ready":False,"symbols":0,"reason":"no_market_data"}
    mature=[r for r in rows if r["candles"]>=policy.min_candles_per_symbol
            and r["features"]>=policy.min_feature_rows_per_symbol]
    poc=await pool.fetchval("""SELECT count(*) FROM (SELECT 1 FROM poc_lifecycle
      WHERE first_touch_ts IS NOT NULL LIMIT $1) x""",_limit(policy.min_poc_events))
    levels=await pool.fetchval("SELECT count(*) FROM (SELECT 1 FROM level_events LIMIT $1) x",
                               _limit(policy.min_level_events))
    ready=(len(mature)>=policy.min_symbols and poc>=policy.min_poc_events and levels>=policy.min_level_events)
    return {"state":RESEARCH_READY if ready else WARMING,"ready":ready,
      "symbols":symbols,"mature_symbols":len(mature),"poc_events":poc,"level_events":levels,
      "reason":None if ready else "insufficient_history"}

def research_allowed(snapshot):
    return bool(snapshot.get("ready")) and snapshot.get("state")==RESEARCH_READY
