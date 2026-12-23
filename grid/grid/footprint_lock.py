"""Serialize writes, compaction and deletion for one symbol and UTC day."""

from datetime import datetime, time, timedelta, timezone


class PrunedFootprintDay(RuntimeError):
    """Raw data was retired; restore the entire day before rematerializing it."""


async def lock_day(con, symbol, day):
    await con.execute("SELECT pg_advisory_xact_lock(hashtext($1), $2)",
                      "grid-footprint:" + symbol, day.toordinal())


async def raw_day_pruned(con, symbol, day):
    start = datetime.combine(day, time(), tzinfo=timezone.utc)
    return await con.fetchval("""SELECT EXISTS(
      SELECT 1 FROM volume_profile_1d d WHERE d.symbol=$1 AND d.day=$2 AND
      (d.raw_pruned OR (d.raw_rows>0 AND NOT EXISTS(
          SELECT 1 FROM footprint_1m f WHERE f.symbol=$1 AND f.ts>=$3 AND f.ts<$4)))
    )""", symbol, day, start, start + timedelta(days=1))
