COUNTED_TABLES=("market_events","orderbook_snapshots","derivatives_metrics","footprint_1m",
                "candles_1m","footprint_profile_1h","volume_profile_1d",
                "market_event_blocks","orderbook_minute_1m")

async def database_stats(pool):
    async with pool.acquire() as c:
        db=await c.fetchrow("""
        SELECT current_database() AS name,
               pg_database_size(current_database()) AS bytes,
               pg_size_pretty(pg_database_size(current_database())) AS pretty
        """)
        tables=await c.fetch("""
        SELECT relname AS table_name,
               pg_total_relation_size(relid) AS bytes,
               pg_size_pretty(pg_total_relation_size(relid)) AS pretty
        FROM pg_catalog.pg_statio_user_tables
        ORDER BY pg_total_relation_size(relid) DESC
        LIMIT 20
        """)
        # Planner estimates, not count(*): exact counts of footprint_1m and the
        # other big tables scan hundreds of millions of rows. reltuples is -1
        # (unknown) until the first VACUUM/ANALYZE; fall back to n_live_tup.
        estimates=await c.fetch("""
        SELECT t.name,
               CASE WHEN cls.oid IS NULL THEN NULL
                    WHEN cls.reltuples>=0 THEN cls.reltuples::bigint
                    ELSE coalesce(st.n_live_tup,0) END AS rows
        FROM unnest($1::text[]) AS t(name)
        LEFT JOIN pg_catalog.pg_class cls ON cls.oid=to_regclass(t.name)
        LEFT JOIN pg_catalog.pg_stat_user_tables st ON st.relid=cls.oid
        """,list(COUNTED_TABLES))
        counts={r["name"]:r["rows"] for r in estimates}
        pending=await c.fetch("""
        SELECT dataset,
               count(*) AS symbols,
               min(analyzed_through) AS min_watermark,
               max(analyzed_through) AS max_watermark
        FROM analysis_watermarks
        GROUP BY dataset
        ORDER BY dataset
        """)
        return {
            "database":dict(db),
            "tables":[dict(x) for x in tables],
            "counts":counts,
            "counts_estimated":True,
            "watermarks":[dict(x) for x in pending],
        }
