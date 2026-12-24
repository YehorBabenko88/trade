"""The one definition of a stored market minute (OHLCV), shared by every reader.

Grid keeps two 1m price sources:

- ``candles_1m``: built from the exchange's own trades (live stream or daily
  archive files), with trade fields (buy/sell volume, delta, trade count, POC)
  and a ``quality_status``;
- ``ohlcv_1m``: exchange klines from the REST backfill (OHLC, volume, turnover).

Before this module each reader chose differently (docs/SYSTEM-CONSISTENCY-AUDIT.md
S-1, S-2, S-4, S-5, S-6, M-1): the chart API read only trade candles, the Math
history document preferred klines, the level warm-up preferred trade candles and
``/overview`` read only klines. Now ``/market/v1/candles``, ``/market/v1/overview``,
``compute_history`` (the Math document), the ``DerivedPipeline`` level warm-up and
``history_analysis`` all read through the rules here.

Source precedence for one minute (first match wins), with the ``quality`` it gets:

1. ``candles_1m`` with ``quality_status='GOOD'``                -> ``GOOD``
2. ``candles_1m`` with ``quality_status='ARCHIVE'`` on a day with a VERIFIED or
   COMPACTED archive manifest (complete trade file, SHA-256 and row counts
   checked)                                                      -> ``ARCHIVE_VERIFIED``
3. ``ohlcv_1m`` (exchange kline)                                 -> ``KLINE``
4. any other ``candles_1m`` row (DEGRADED, unverified ARCHIVE, UNKNOWN, ...)
                                                                 -> ``DEGRADED``
5. no row at all, but the minute is *confirmed quiet* (below)    -> ``QUIET``
6. otherwise the minute is missing (no row; readiness reports a gap).

Trade fields (buy/sell volume, delta, trade count, POC) exist only in
``candles_1m`` and are reported from it whatever won the OHLC. Volume and
turnover come from the winning source: a trade candle has volume buy+sell and
no turnover, a kline has its own volume and turnover.

Quiet minute (no trades on the exchange): the minute has no row in either table,
its UTC day has a VERIFIED/COMPACTED manifest, the day's trade candles are still
stored (S-6: at least the manifest's ``derived_candles`` rows exist for the day,
so a day whose ``candles_1m`` retention deleted rows, partly or wholly, is never
refilled with invented flat candles; ``candles_1m`` retention keeps no per-day
record, unlike ``volume_profile_1d.raw_pruned`` for the footprint, so the
stored count is the check), and an earlier price is known. It is a flat candle
at the previous minute's close (by this same precedence), volume 0, no
turnover, ``quiet: true``. It is a real minute: features treat it as one with
zero volume (no gap, no state reset, S-4). A minute missing for any other
reason (collection outage, unverified day, live minute not yet confirmed)
stays missing: live semantics are unchanged.

Signal use: ``DEGRADED`` minutes are present (they count for coverage) but are
not used to generate signals by default (Math ``iter_candles``); the other
qualities are usable.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

GOOD = "GOOD"
ARCHIVE_VERIFIED = "ARCHIVE_VERIFIED"
KLINE = "KLINE"
QUIET = "QUIET"
DEGRADED = "DEGRADED"
QUALITIES = (GOOD, ARCHIVE_VERIFIED, QUIET, KLINE, DEGRADED)
# Worst first is the last: a rolled-up bucket reports its worst minute.
QUALITY_RANK = {q: i for i, q in enumerate(QUALITIES)}
SIGNAL_QUALITIES = frozenset((GOOD, ARCHIVE_VERIFIED, KLINE, QUIET))
VERIFIED_MANIFEST = ("VERIFIED", "COMPACTED")
MINUTE = timedelta(minutes=1)
MINUTE_MS = 60_000
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

# SQL expression: the quality of a candles_1m row ``c`` given manifest join ``m``.
TRADE_QUALITY_SQL = ("CASE WHEN c.quality_status='GOOD' THEN 'GOOD' "
                     "WHEN c.quality_status='ARCHIVE' AND m.archive_date IS NOT NULL THEN 'ARCHIVE_VERIFIED' "
                     "ELSE 'DEGRADED' END")
QUALITY_RANK_SQL = ("CASE {q} WHEN 'GOOD' THEN 0 WHEN 'ARCHIVE_VERIFIED' THEN 1 WHEN 'QUIET' THEN 2 "
                    "WHEN 'KLINE' THEN 3 ELSE 4 END")
_VERIFIED_SQL = "('VERIFIED','COMPACTED')"


def minutes_sql(sym="$1", lo="$2", hi="$3", *, inclusive=False):
    """A subquery of the merged minutes of one symbol with ``lo <= ts < hi``
    (``<= hi`` when ``inclusive``), one row per minute that has any row.

    Columns: ts, open, high, low, close, volume, turnover, quality, quality_rank,
    buy_volume, sell_volume, delta, trade_count, poc_price, quality_status
    (the raw ``candles_1m`` status or NULL), quality_reasons.
    ``sym``/``lo``/``hi`` are SQL expressions (usually parameters).
    """
    op = "<=" if inclusive else "<"
    return f"""(
SELECT ts,
  CASE WHEN use_c THEN c_open ELSE k_open END AS open,
  CASE WHEN use_c THEN c_high ELSE k_high END AS high,
  CASE WHEN use_c THEN c_low ELSE k_low END AS low,
  CASE WHEN use_c THEN c_close ELSE k_close END AS close,
  CASE WHEN use_c THEN c_volume ELSE k_volume END AS volume,
  CASE WHEN use_c THEN NULL::numeric ELSE k_turnover END AS turnover,
  CASE WHEN use_c THEN c_quality ELSE 'KLINE' END AS quality,
  CASE WHEN use_c THEN {QUALITY_RANK_SQL.format(q='c_quality')} ELSE 3 END AS quality_rank,
  buy_volume, sell_volume, delta, trade_count, poc_price, quality_status, quality_reasons
FROM (
  SELECT COALESCE(c.ts, k.ts) AS ts,
    (c.ts IS NOT NULL AND (c.c_quality<>'DEGRADED' OR k.ts IS NULL)) AS use_c,
    c.c_open, c.c_high, c.c_low, c.c_close, c.c_volume, c.c_quality,
    k.open AS k_open, k.high AS k_high, k.low AS k_low, k.close AS k_close,
    k.volume AS k_volume, k.turnover AS k_turnover,
    c.buy_volume, c.sell_volume, c.delta, c.trade_count, c.poc_price, c.quality_status, c.quality_reasons
  FROM (
    SELECT c.ts, c.open AS c_open, c.high AS c_high, c.low AS c_low, c.close AS c_close,
      COALESCE(c.buy_volume,0)+COALESCE(c.sell_volume,0) AS c_volume,
      {TRADE_QUALITY_SQL} AS c_quality,
      c.buy_volume, c.sell_volume, c.delta, c.trade_count, c.poc_price, c.quality_status, c.quality_reasons
    FROM candles_1m c
    LEFT JOIN archive_compaction_manifests m
      ON m.symbol=c.symbol AND m.archive_date=(c.ts AT TIME ZONE 'UTC')::date AND m.status IN {_VERIFIED_SQL}
    WHERE c.symbol={sym} AND c.ts>={lo} AND c.ts{op}{hi}
      AND c.open IS NOT NULL AND c.high IS NOT NULL AND c.low IS NOT NULL AND c.close IS NOT NULL
  ) c
  FULL JOIN (
    SELECT ts, open, high, low, close, volume, turnover FROM ohlcv_1m
    WHERE symbol={sym} AND ts>={lo} AND ts{op}{hi}
  ) k ON k.ts=c.ts
) merged)"""


def last_minute_sql(sym, bound, op):
    """Subquery (ts, close): the newest merged minute with ``ts {op} bound``.

    At equal ``ts`` the precedence above decides (GOOD/verified trade candle,
    then kline, then any other trade candle). Two index probes.
    """
    return f"""(SELECT ts, close FROM (
  (SELECT c.ts, c.close,
     CASE WHEN c.quality_status='GOOD' OR (c.quality_status='ARCHIVE' AND EXISTS(
       SELECT 1 FROM archive_compaction_manifests m WHERE m.symbol=c.symbol
         AND m.archive_date=(c.ts AT TIME ZONE 'UTC')::date AND m.status IN {_VERIFIED_SQL})) THEN 0 ELSE 2 END AS pri
   FROM candles_1m c WHERE c.symbol={sym} AND c.ts{op}{bound} AND c.close IS NOT NULL ORDER BY c.ts DESC LIMIT 1)
  UNION ALL
  (SELECT o.ts, o.close, 1 FROM ohlcv_1m o WHERE o.symbol={sym} AND o.ts{op}{bound} AND o.close IS NOT NULL
   ORDER BY o.ts DESC LIMIT 1)
) p ORDER BY ts DESC, pri LIMIT 1)"""


# Close of the newest merged minute strictly before $2 (price of a leading quiet minute).
PREV_CLOSE_SQL = f"SELECT close FROM {last_minute_sql('$1', '$2', '<')} l"
# Newest merged minute at or before $2 (any source).
LATEST_SQL = """SELECT GREATEST(
  (SELECT max(ts) FROM candles_1m WHERE symbol=$1 AND ts<=$2),
  (SELECT max(ts) FROM ohlcv_1m WHERE symbol=$1 AND ts<=$2))"""

# Days whose missing minutes are confirmed quiet: verified manifest, and the day's
# trade candles still stored (S-6). $2/$3 bound the days (inclusive); $4, when
# not NULL, restricts them to those dates (the days a reader actually lacks).
QUIET_DAYS_SQL = f"""
SELECT m.archive_date FROM archive_compaction_manifests m
WHERE m.symbol=$1 AND m.archive_date BETWEEN $2::date AND $3::date AND m.status IN {_VERIFIED_SQL}
  AND ($4::date[] IS NULL OR m.archive_date = ANY($4::date[]))
  AND m.derived_candles <= (
    SELECT count(*) FROM candles_1m c WHERE c.symbol=m.symbol
      AND c.ts >= m.archive_date::timestamp AT TIME ZONE 'UTC'
      AND c.ts < (m.archive_date + 1)::timestamp AT TIME ZONE 'UTC')
"""


def day_of(ts):
    return ts.astimezone(timezone.utc).date()


def dt_of_ms(ms):
    return _EPOCH + timedelta(milliseconds=int(ms))


async def _has_manifests(con):
    if not hasattr(con, "fetchval"):
        return False
    return bool(await con.fetchval("SELECT to_regclass('archive_compaction_manifests') IS NOT NULL"))


async def quiet_days(con, symbol, first_day, last_day, only=None):
    """Set of UTC dates in [first_day, last_day] whose missing minutes are quiet.

    Readers without the archive schema (stripped-down stores) get none: a
    missing minute then stays missing, which is the safe side.
    """
    if isinstance(first_day, datetime):
        first_day = day_of(first_day)
    if isinstance(last_day, datetime):
        last_day = day_of(last_day)
    if not await _has_manifests(con):
        return set()
    return {r["archive_date"] for r in await con.fetch(
        QUIET_DAYS_SQL, symbol, first_day, last_day, None if only is None else sorted(only))}


async def prev_close(con, symbol, before):
    """Close of the newest merged minute before ``before`` (None if none)."""
    return await con.fetchval(PREV_CLOSE_SQL, symbol, before)


def quality_of_trade_row(quality_status, verified):
    """Quality of a ``candles_1m`` row by the precedence above (no kline considered)."""
    if quality_status == "GOOD":
        return GOOD
    if quality_status == "ARCHIVE" and verified:
        return ARCHIVE_VERIFIED
    return DEGRADED


def worst(qualities):
    qualities = [q for q in qualities if q is not None]
    return max(qualities, key=QUALITY_RANK.__getitem__) if qualities else None


def fill_quiet_rows(rows, start_ms, end_ms, quiet, last_close):
    """Insert quiet minutes into time-sorted 1m document rows (``open_time`` ms).

    ``rows`` carry ``open_time`` and ``close``; ``quiet`` is a set of dates;
    ``last_close`` is the close before ``start_ms`` (or None). A quiet row is
    ``{"open_time", "open"="high"="low"="close"=last close, "volume": "0",
    "quiet": True, "quality": "QUIET"}`` (a v1 document drops ``quality``).
    """
    if not quiet:
        return list(rows)
    by_time = {c["open_time"]: c for c in rows}
    last = last_close
    out = []
    for t in range(start_ms, end_ms + 1, MINUTE_MS):
        c = by_time.get(t)
        if c is not None:
            out.append(c)
            last = c["close"]
        elif last is not None and dt_of_ms(t).date() in quiet:
            out.append({"open_time": t, "open": last, "high": last, "low": last, "close": last,
                        "volume": "0", "quiet": True, "quality": QUIET})
    return out


def quiet_trade_row(symbol, ts, close):
    """A confirmed quiet minute as a ``candles_1m``-shaped row for the feature
    pipeline: flat at ``close``, zero volume, no POC, quality GOOD (it is a real
    minute of a verified day), flagged ``quiet``."""
    return {"symbol": symbol, "ts": ts, "open": close, "high": close, "low": close, "close": close,
            "buy_volume": 0, "sell_volume": 0, "delta": 0, "trade_count": 0, "poc_price": None,
            "quality_status": "GOOD", "quality_reasons": [], "quiet": True}


def bucket_minutes(start, step_minutes, latest):
    """Minutes of the bucket starting at ``start`` that are not after ``latest``."""
    if latest < start:
        return 0
    return min(step_minutes, int((latest - start) / MINUTE) + 1)


def apply_quiet_to_buckets(rows, step, lo, latest, quiet, last_close):
    """Fold confirmed quiet minutes into rolled-up buckets (``/candles``).

    ``rows``: dicts with bucket, open, high, low, close, volume, minutes,
    first_ts, last_ts, quality_rank, ... for every bucket that has stored
    minutes, sorted. Buckets are epoch-aligned and never cross a UTC day for
    timeframes up to 1d, so each bucket is quiet-eligible or not as a whole.
    Quiet minutes are added only up to ``latest`` (the newest stored minute):
    a later minute of the same day is not known yet to this request.

    A quiet minute is flat at the previous close, so inside a bucket it moves
    nothing but ``minutes``; leading quiet minutes set ``open`` to the previous
    close (and may widen high/low); a bucket of only quiet minutes becomes a
    flat bucket with volume 0. Returns new sorted rows with ``quiet_minutes``.
    """
    n = int(step / MINUTE)
    by_bucket = {r["bucket"]: r for r in rows}
    out = []
    last = last_close
    b = lo
    while b <= latest:
        row = by_bucket.get(b)
        eligible = day_of(b) in quiet
        span = bucket_minutes(b, n, latest)
        if row is None:
            if eligible and last is not None and span:
                out.append({"bucket": b, "open": last, "high": last, "low": last, "close": last,
                            "volume": 0, "turnover": None, "buy_volume": None, "sell_volume": None,
                            "delta": None, "trade_count": None, "minutes": span, "quiet_minutes": span,
                            "first_ts": b, "last_ts": b + MINUTE * (span - 1), "first_poc": None,
                            "quality_rank": QUALITY_RANK[QUIET]})
            b += step
            continue
        row = dict(row)
        row["quiet_minutes"] = 0
        if eligible:
            missing = span - int(row["minutes"])
            leading = int((row["first_ts"] - b) / MINUTE)
            if last is None:
                missing -= leading  # no earlier price: leading minutes stay missing
            elif leading:
                row["open"] = last
                row["high"] = max(row["high"], last)
                row["low"] = min(row["low"], last)
            if missing > 0:
                row["quiet_minutes"] = missing
                row["minutes"] = int(row["minutes"]) + missing
                row["quality_rank"] = max(int(row["quality_rank"]), QUALITY_RANK[QUIET])
                if row["bucket"] + MINUTE * (span - 1) > row["last_ts"]:
                    row["last_ts"] = row["bucket"] + MINUTE * (span - 1)
        out.append(row)
        last = row["close"]
        b += step
    return out
