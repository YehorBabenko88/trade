from __future__ import annotations
import json
import logging
from .level_pipeline import LevelPipeline
from .pattern_events import PatternRecorder
from .level_generator import _period
from .poc_lifecycle import PocLifecycleTracker,PocLevel
from .control_state import set_consumer_watermarks
from .retention_v2 import register_consumer
from .minute_source import minutes_sql

log=logging.getLogger("derived_pipeline")

# An earlier first touch already stored (grid.untouched found it in minutes that came late) stays.
POC_UPDATE_SQL="""UPDATE poc_lifecycle SET status=$3,first_touch_ts=LEAST(first_touch_ts,$4),
  first_touch_minutes=CASE WHEN first_touch_ts<$4 THEN first_touch_minutes ELSE $5 END,
  first_touch_kind=CASE WHEN first_touch_ts<$4 THEN first_touch_kind ELSE $6 END,
  cross_ts=LEAST(cross_ts,$7),acceptance_ts=$8,
  touch_count=GREATEST(touch_count,$9),max_distance_pct=GREATEST(max_distance_pct,$10),last_checked_ts=$11
  WHERE symbol=$1 AND source_ts=$2"""

WARM_SQL=f"""SELECT min(ts) min_ts,max(ts) max_ts,max(high) high,min(low) low,
  (array_agg(open ORDER BY ts))[1] open,(array_agg(close ORDER BY ts DESC))[1] close
FROM {minutes_sql('$1','$2','$3')} d"""

# (dataset, consumer, required). Both features and POC lifecycle work from the
# minute being processed and never read stored footprint_1m rows, so they do not
# hold back its retention; the compaction record does (retention_v2).
CONSUMERS=(
    ("candles_1m","unified_features",True),("candles_1m","level_pipeline",True),
    ("candles_1m","poc_lifecycle",True),("footprint_1m","unified_features",False),
    ("footprint_1m","poc_lifecycle",False))

class DerivedPipeline:
    """Continue imported history with live causal features, HTF levels and POC lifecycle."""
    def __init__(self,pool,poc_max_open=5000):
        self.pool=pool
        self.levels=LevelPipeline(pool)
        self.poc=PocLifecycleTracker(max_open=int(poc_max_open))
        self.patterns=PatternRecorder(pool)
        self.warmed=set()
        self.restored=set()
        self.started=False

    async def start(self):
        if self.started:return
        # Per-symbol state (active levels, open POCs) is loaded on the symbol's first
        # minute, so state that the history replay persisted after startup is included.
        for ds,consumer,required in CONSUMERS:
            await register_consumer(self.pool,ds,consumer,required=required,active=True)
        self.started=True

    async def restore_symbol(self,symbol,through=None):
        """Load one symbol's active levels and open POCs (optionally up to ``through``)."""
        self.levels.tracker.levels.pop(symbol,None)
        rows=await self.pool.fetch("""SELECT timeframe,level_kind,source_ts,price,test_count
          FROM historical_levels WHERE symbol=$1 AND active=true
            AND ($2::timestamptz IS NULL OR available_ts<=$2)""",symbol,through)
        for r in rows:
            side="RESISTANCE" if r["level_kind"]=="HIGH" else "SUPPORT"
            x=self.levels.tracker.register(symbol,r["timeframe"],r["level_kind"],r["source_ts"],r["price"],side)
            x.tests=int(r["test_count"] or 0)
        open_=[]
        # Every untouched POC, whatever its age, and the newest of the others.
        for r in await self.pool.fetch("""SELECT * FROM (
          (SELECT * FROM poc_lifecycle WHERE symbol=$1 AND status='NAKED' AND ($2::timestamptz IS NULL OR source_ts<=$2))
          UNION ALL (SELECT * FROM poc_lifecycle
          WHERE symbol=$1 AND status IN ('TOUCHED','CROSSED') AND ($2::timestamptz IS NULL OR source_ts<=$2)
          ORDER BY source_ts DESC LIMIT $3)) x ORDER BY source_ts""",symbol,through,self.poc.max_open):
            x=PocLevel(r["source_ts"],float(r["poc_price"]),float(r["source_close"] or r["poc_price"]))
            x.status=r["status"];x.first_touch_ts=r["first_touch_ts"];x.first_touch_minutes=r["first_touch_minutes"]
            x.first_touch_kind=r["first_touch_kind"];x.cross_ts=r["cross_ts"];x.acceptance_ts=r["acceptance_ts"]
            x.touch_count=int(r["touch_count"] or 0);x.max_distance_pct=float(r["max_distance_pct"] or 0)
            open_.append(x)
        self.poc.restore(symbol,open_)
        self.restored.add(symbol)

    async def _warm_generator(self,symbol,ts):
        if symbol in self.warmed:return
        for tf in self.levels.generator.timeframes:
            start,_=_period(ts,tf)
            # The open period so far, by the shared minute precedence
            # (grid.minute_source), the same OHLC Math and /candles see.
            row=await self.pool.fetchrow(WARM_SQL,symbol,start,ts)
            if row and row["min_ts"] is not None:
                _,end=_period(ts,tf)
                self.levels.generator.current[(symbol,tf)]={
                    "start":start,"end":end,"high":float(row["high"]),"low":float(row["low"]),
                    "open":float(row["open"]),"close":float(row["close"])}
        self.warmed.add(symbol)

    async def _persist_poc(self,symbol,x,ts):
        await self.pool.execute(POC_UPDATE_SQL,
          symbol,x.source_ts,x.status,x.first_touch_ts,x.first_touch_minutes,x.first_touch_kind,
          x.cross_ts,x.acceptance_ts,int(x.touch_count),float(x.max_distance_pct),ts)

    async def on_candle(self,row,built):
        if not self.started:await self.start()
        symbol=row["symbol"];ts=row["ts"]
        if symbol not in self.restored:await self.restore_symbol(symbol)
        await self._warm_generator(symbol,ts)
        level_events=await self.levels.on_candle(row,built)

        changed=self.poc.observe(symbol,ts,row["open"],row["high"],row["low"],row["close"])
        seen=set()
        for _,x in changed:
            key=x.source_ts
            if key in seen:continue
            seen.add(key);await self._persist_poc(symbol,x,ts)

        new=self.poc.register(symbol,ts,row.get("poc_price"),row["close"])
        if new is not None:
            await self._insert_poc(symbol,ts,row,built)

        patterns=await self._patterns(row)

        await self._set_watermarks(symbol,ts)
        return {"level_events":len(level_events),"poc_changes":len(changed),"poc_registered":new is not None,
                "pattern_events":patterns}

    async def _patterns(self,row):
        # Closed-bar candle/cluster patterns (grid.pattern_events). A failure here
        # must not stop levels, POCs or the minute itself: the symbol's pattern
        # state is rebuilt from the database on its next minute.
        try:
            return await self.patterns.on_candle(row)
        except Exception:
            self.patterns.reset(row["symbol"])
            log.exception("pattern events failed",extra={"event":"pattern_events_failed","component":row["symbol"]})
            return 0

    async def _set_watermarks(self,symbol,ts):
        await set_consumer_watermarks(self.pool,[
            (ds,consumer,symbol,ts,required) for ds,consumer,required in CONSUMERS
        ])

    async def _insert_poc(self,symbol,ts,row,built):
        features=built.get("features",built)
        await self.pool.execute("""INSERT INTO poc_lifecycle
          (symbol,source_ts,poc_price,source_close,source_regime,source_features,status,last_checked_ts)
          VALUES($1,$2,$3,$4,$5,$6::jsonb,'NAKED',$2)
          ON CONFLICT(symbol,source_ts) DO UPDATE SET poc_price=EXCLUDED.poc_price,
          source_close=EXCLUDED.source_close,source_regime=EXCLUDED.source_regime,
          source_features=EXCLUDED.source_features""",
          symbol,ts,row["poc_price"],row["close"],built.get("regime"),
          json.dumps(features,default=str))
