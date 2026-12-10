"""Diagnostic SQL for PostgreSQL 13+ (verified on 16.2).

Every statement is read-only. Column names are chosen so that the PostgreSQL
and MySQL variants hand the same row contract to the check code.
"""

# --------------------------------------------------------------------------- locks
LOCKS = """
-- Blocking sessions: one row per (blocked session x session that blocks it).
SELECT
    blocked.pid                                             AS blocked_pid,
    blocked.usename                                         AS blocked_user,
    blocked.application_name                                AS blocked_app,
    COALESCE(blocked.client_addr::text, 'local')            AS blocked_client,
    blocked.state                                           AS blocked_state,
    COALESCE(blocked.wait_event_type || ':' || blocked.wait_event, '') AS blocked_wait,
    ROUND(EXTRACT(EPOCH FROM (now() - blocked_lock.waitstart))::numeric, 1) AS wait_seconds,
    LEFT(regexp_replace(COALESCE(blocked.query, ''), '\\s+', ' ', 'g'), 200) AS blocked_query,
    blocker.pid                                             AS blocker_pid,
    COALESCE(blocker.usename, '(internal)')                 AS blocker_user,
    COALESCE(blocker.application_name, '')                  AS blocker_app,
    COALESCE(blocker.client_addr::text, 'local')            AS blocker_client,
    COALESCE(blocker.state, '')                             AS blocker_state,
    COALESCE(ROUND(EXTRACT(EPOCH FROM (now() - blocker.xact_start))::numeric, 1), 0) AS blocker_xact_seconds,
    LEFT(regexp_replace(COALESCE(blocker.query, ''), '\\s+', ' ', 'g'), 200) AS blocker_query,
    blocked_lock.locktype                                   AS lock_type,
    blocked_lock.mode                                       AS lock_mode,
    COALESCE(blocked_lock.relation::regclass::text,
             CASE WHEN blocked_lock.transactionid IS NOT NULL
                  THEN 'xid ' || blocked_lock.transactionid::text
                  ELSE blocked_lock.locktype END)             AS relation
FROM pg_locks AS blocked_lock
JOIN pg_stat_activity AS blocked
  ON blocked.pid = blocked_lock.pid
JOIN LATERAL unnest(pg_blocking_pids(blocked_lock.pid)) AS bp(pid) ON TRUE
LEFT JOIN pg_stat_activity AS blocker
  ON blocker.pid = bp.pid
WHERE NOT blocked_lock.granted
  AND blocked_lock.pid <> pg_backend_pid()
ORDER BY wait_seconds DESC NULLS LAST
LIMIT %(top_n)s
"""

# pg_locks.waitstart only exists from PostgreSQL 14; on 13 the blocked query's
# start time is the closest available reference point.
LOCKS_PG13 = LOCKS.replace(
    "ROUND(EXTRACT(EPOCH FROM (now() - blocked_lock.waitstart))::numeric, 1) AS wait_seconds",
    "ROUND(EXTRACT(EPOCH FROM (now() - blocked.query_start))::numeric, 1) AS wait_seconds",
)

# --------------------------------------------------------------------- transactions
TRANSACTIONS = """
-- Sessions that hold a transaction or a query open too long.
SELECT
    pid,
    usename                                                 AS "user",
    application_name                                        AS app,
    COALESCE(client_addr::text, 'local')                    AS client,
    datname                                                 AS "database",
    state,
    COALESCE(wait_event_type || ':' || wait_event, '')      AS wait,
    COALESCE(ROUND(EXTRACT(EPOCH FROM (now() - xact_start))::numeric, 1), 0)  AS xact_seconds,
    COALESCE(ROUND(EXTRACT(EPOCH FROM (now() - state_change))::numeric, 1), 0) AS state_seconds,
    COALESCE(ROUND(EXTRACT(EPOCH FROM (now() - query_start))::numeric, 1), 0)  AS query_seconds,
    LEFT(regexp_replace(COALESCE(query, ''), '\\s+', ' ', 'g'), 240) AS query,
    CASE
        WHEN state IN ('idle in transaction', 'idle in transaction (aborted)') THEN 'idle in transaction'
        WHEN state = 'active' THEN 'long running query'
        ELSE 'open transaction'
    END                                                     AS issue
FROM pg_stat_activity
WHERE pid <> pg_backend_pid()
  AND backend_type = 'client backend'
  AND (
        (state = 'active'
         AND query_start IS NOT NULL
         AND now() - query_start > make_interval(secs => %(long_query_seconds)s))
     OR (state IN ('idle in transaction', 'idle in transaction (aborted)')
         AND now() - state_change > make_interval(secs => %(idle_in_xact_seconds)s))
     OR (xact_start IS NOT NULL
         AND state <> 'idle'
         AND now() - xact_start > make_interval(secs => %(long_xact_seconds)s))
      )
ORDER BY xact_seconds DESC
LIMIT %(top_n)s
"""

# -------------------------------------------------------------------------- indexes
INDEXES_UNUSED = """
-- Indexes that have never been used since the statistics were reset.
WITH db_stats AS (
    SELECT COALESCE(stats_reset, pg_postmaster_start_time()) AS since
    FROM pg_stat_database
    WHERE datname = current_database()
)
SELECT
    s.schemaname                                            AS schema_name,
    s.relname                                               AS table_name,
    s.indexrelname                                          AS index_name,
    s.idx_scan                                              AS index_scans,
    pg_relation_size(s.indexrelid)                          AS index_bytes,
    pg_total_relation_size(s.relid)                         AS table_bytes,
    pg_get_indexdef(s.indexrelid)                           AS definition,
    (SELECT GREATEST(EXTRACT(EPOCH FROM (now() - since)), 0)::bigint FROM db_stats) AS stats_age_seconds
FROM pg_stat_user_indexes AS s
JOIN pg_index AS i ON i.indexrelid = s.indexrelid
WHERE s.idx_scan = 0
  AND i.indisvalid
  AND NOT i.indisprimary
  AND NOT i.indisunique
  AND NOT i.indisreplident
  AND NOT EXISTS (SELECT 1 FROM pg_constraint c WHERE c.conindid = s.indexrelid)
  AND NOT EXISTS (SELECT 1 FROM pg_depend d
                  WHERE d.objid = s.indexrelid AND d.deptype = 'e')
  AND pg_relation_size(s.indexrelid) >= %(min_index_bytes)s
ORDER BY pg_relation_size(s.indexrelid) DESC
LIMIT %(top_n)s
"""

INDEXES_DUPLICATE = """
-- Pairs of indexes with an identical column list, operator classes,
-- sort options and predicate: one of them is pure overhead.
WITH idx AS (
    SELECT
        i.indexrelid,
        i.indrelid,
        n.nspname                                           AS schema_name,
        c.relname                                           AS table_name,
        ci.relname                                          AS index_name,
        i.indkey::text                                      AS column_numbers,
        i.indclass::text                                    AS opclasses,
        i.indoption::text                                   AS options,
        COALESCE(pg_get_expr(i.indpred, i.indrelid), '')    AS predicate,
        COALESCE(pg_get_expr(i.indexprs, i.indrelid), '')   AS expressions,
        i.indisunique,
        pg_relation_size(i.indexrelid)                      AS index_bytes,
        pg_get_indexdef(i.indexrelid)                       AS definition
    FROM pg_index AS i
    JOIN pg_class AS c ON c.oid = i.indrelid
    JOIN pg_class AS ci ON ci.oid = i.indexrelid
    JOIN pg_namespace AS n ON n.oid = c.relnamespace
    WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
      AND c.relkind IN ('r', 'm', 'p')
      AND i.indisvalid
)
SELECT
    a.schema_name,
    a.table_name,
    a.index_name,
    b.index_name                                            AS duplicate_of,
    a.index_bytes,
    b.index_bytes                                           AS duplicate_bytes,
    a.definition,
    b.definition                                            AS duplicate_definition
FROM idx AS a
JOIN idx AS b
  ON a.indrelid = b.indrelid
 AND a.indexrelid < b.indexrelid
 AND a.column_numbers = b.column_numbers
 AND a.opclasses = b.opclasses
 AND a.options = b.options
 AND a.predicate = b.predicate
 AND a.expressions = b.expressions
ORDER BY a.index_bytes DESC
LIMIT %(top_n)s
"""

INDEXES_PREFIX = """
-- Non-unique indexes whose columns are a leading prefix of another index on
-- the same table: the longer index already serves every lookup.
WITH idx AS (
    SELECT
        i.indexrelid,
        i.indrelid,
        n.nspname                                           AS schema_name,
        c.relname                                           AS table_name,
        ci.relname                                          AS index_name,
        (string_to_array(i.indkey::text, ' '))::smallint[]  AS columns,
        i.indoption::text                                   AS options,
        COALESCE(pg_get_expr(i.indpred, i.indrelid), '')    AS predicate,
        i.indisunique,
        pg_relation_size(i.indexrelid)                      AS index_bytes,
        pg_get_indexdef(i.indexrelid)                       AS definition
    FROM pg_index AS i
    JOIN pg_class AS c ON c.oid = i.indrelid
    JOIN pg_class AS ci ON ci.oid = i.indexrelid
    JOIN pg_namespace AS n ON n.oid = c.relnamespace
    WHERE n.nspname NOT IN ('pg_catalog', 'information_schema')
      AND c.relkind IN ('r', 'm', 'p')
      AND i.indisvalid
)
SELECT
    a.schema_name,
    a.table_name,
    a.index_name,
    b.index_name                                            AS superset_index,
    array_length(a.columns, 1)                              AS prefix_columns,
    array_length(b.columns, 1)                              AS superset_columns,
    a.index_bytes,
    a.definition,
    b.definition                                            AS superset_definition
FROM idx AS a
JOIN idx AS b
  ON a.indrelid = b.indrelid
 AND a.indexrelid <> b.indexrelid
 AND NOT a.indisunique
 AND a.predicate = ''
 AND b.predicate = ''
 AND NOT (0 = ANY (a.columns))
 AND NOT (0 = ANY (b.columns))
 AND array_length(a.columns, 1) < array_length(b.columns, 1)
 AND a.columns = b.columns[1:array_length(a.columns, 1)]
ORDER BY a.index_bytes DESC
LIMIT %(top_n)s
"""

INDEXES_INVALID = """
-- Indexes left invalid by a failed CREATE INDEX CONCURRENTLY or a crashed
-- reindex: they are maintained on write but ignored by the planner.
SELECT
    n.nspname                                               AS schema_name,
    c.relname                                               AS table_name,
    ci.relname                                              AS index_name,
    pg_get_indexdef(i.indexrelid)                           AS definition,
    pg_relation_size(i.indexrelid)                          AS index_bytes
FROM pg_index AS i
JOIN pg_class AS c ON c.oid = i.indrelid
JOIN pg_class AS ci ON ci.oid = i.indexrelid
JOIN pg_namespace AS n ON n.oid = c.relnamespace
WHERE NOT i.indisvalid
ORDER BY n.nspname, c.relname
LIMIT %(top_n)s
"""

# ---------------------------------------------------------------------------- bloat
BLOAT = """
-- Table bloat estimate (no extension required).
--
-- Expected heap pages are derived from pg_stats average column widths and the
-- 24-byte tuple header, then compared with the real relpages. This is an
-- estimate for prioritising VACUUM / VACUUM FULL work, not an exact figure;
-- dead tuple counts and last vacuum times are reported alongside it.
WITH tables AS (
    SELECT
        n.nspname                                           AS schema_name,
        c.relname                                           AS table_name,
        c.oid                                               AS relid,
        c.reltuples,
        c.relpages,
        s.n_live_tup,
        s.n_dead_tup,
        s.last_vacuum,
        s.last_autovacuum,
        pg_relation_size(c.oid)                             AS heap_bytes,
        pg_total_relation_size(c.oid)                       AS total_bytes
    FROM pg_class AS c
    JOIN pg_namespace AS n ON n.oid = c.relnamespace
    LEFT JOIN pg_stat_user_tables AS s ON s.relid = c.oid
    WHERE c.relkind = 'r'
      AND n.nspname NOT IN ('pg_catalog', 'information_schema')
      AND pg_total_relation_size(c.oid) >= %(min_table_bytes)s
),
widths AS (
    SELECT
        t.*,
        COALESCE((
            SELECT SUM(COALESCE(ps.avg_width, 32))
            FROM pg_stats AS ps
            WHERE ps.schemaname = t.schema_name AND ps.tablename = t.table_name
        ), 0) AS row_width
    FROM tables AS t
),
estimates AS (
    SELECT
        w.*,
        (w.reltuples * (w.row_width + 24))::numeric
            / NULLIF(current_setting('block_size')::int - 24, 0)         AS expected_pages
    FROM widths AS w
    WHERE w.reltuples > 0 AND w.row_width > 0 AND w.relpages > 0
)
SELECT
    schema_name,
    table_name,
    heap_bytes,
    total_bytes,
    reltuples::bigint                                       AS estimated_rows,
    COALESCE(n_live_tup, 0)                                 AS live_rows,
    COALESCE(n_dead_tup, 0)                                 AS dead_rows,
    ROUND(100.0 * COALESCE(n_dead_tup, 0)
          / NULLIF(COALESCE(n_live_tup, 0) + COALESCE(n_dead_tup, 0), 0), 1) AS dead_pct,
    relpages                                                AS heap_pages,
    ROUND(expected_pages)::bigint                            AS expected_pages,
    ROUND(100.0 * (relpages - expected_pages) / NULLIF(relpages, 0), 1) AS bloat_pct,
    GREATEST(relpages - expected_pages, 0)::bigint
        * current_setting('block_size')::bigint              AS reclaimable_bytes,
    row_width                                               AS avg_row_width,
    last_vacuum,
    last_autovacuum
FROM estimates
ORDER BY GREATEST(relpages - expected_pages, 0) DESC, COALESCE(n_dead_tup, 0) DESC
LIMIT %(top_n)s
"""

# ---------------------------------------------------------------------------- cache
CACHE_DATABASE = """
-- Database-wide buffer cache efficiency plus temp-file and deadlock counters.
SELECT
    current_database()                                      AS "database",
    blks_hit,
    blks_read,
    blks_hit + blks_read                                    AS block_accesses,
    ROUND(100.0 * blks_hit / NULLIF(blks_hit + blks_read, 0), 2)  AS cache_hit_pct,
    temp_files,
    temp_bytes,
    pg_size_pretty(temp_bytes)                              AS temp_bytes_pretty,
    deadlocks,
    xact_commit,
    xact_rollback,
    stats_reset,
    pg_database_size(current_database())                    AS database_bytes,
    pg_size_pretty(pg_database_size(current_database()))    AS database_size,
    pg_size_bytes(current_setting('shared_buffers'))  AS shared_buffers_bytes
FROM pg_stat_database
WHERE datname = current_database()
"""

CACHE_TABLES = """
-- Tables whose heap reads mostly miss the cache: the working set does not fit.
SELECT
    schemaname                                              AS schema_name,
    relname                                                 AS table_name,
    heap_blks_read,
    heap_blks_hit,
    ROUND(100.0 * heap_blks_hit / NULLIF(heap_blks_hit + heap_blks_read, 0), 2) AS heap_hit_pct,
    idx_blks_read,
    idx_blks_hit,
    ROUND(100.0 * idx_blks_hit / NULLIF(idx_blks_hit + idx_blks_read, 0), 2)    AS idx_hit_pct,
    heap_blks_read * current_setting('block_size')::bigint  AS heap_read_bytes
FROM pg_statio_user_tables
WHERE heap_blks_read + heap_blks_hit > 0
ORDER BY heap_blks_read DESC
LIMIT %(top_n)s
"""

CACHE_SETTINGS = """
-- Memory settings that drive cache behaviour, so a report carries its context.
SELECT
    name,
    setting,
    COALESCE(unit, '')                                      AS unit,
    source
FROM pg_settings
WHERE name IN ('shared_buffers', 'effective_cache_size', 'work_mem',
               'maintenance_work_mem', 'max_connections', 'max_wal_size',
               'random_page_cost', 'checkpoint_completion_target')
ORDER BY name
"""

CACHE_CONNECTIONS = """
-- Connection saturation: how close the instance is to max_connections.
SELECT
    count(*)                                                AS total_sessions,
    count(*) FILTER (WHERE state = 'active')                AS active_sessions,
    count(*) FILTER (WHERE state = 'idle')                  AS idle_sessions,
    count(*) FILTER (WHERE state IN ('idle in transaction',
                                     'idle in transaction (aborted)')) AS idle_in_xact_sessions,
    count(*) FILTER (WHERE backend_type = 'client backend')  AS client_sessions,
    current_setting('max_connections')::int                  AS max_connections,
    ROUND(100.0 * count(*) FILTER (WHERE backend_type = 'client backend')
          / NULLIF(current_setting('max_connections')::int, 0), 1) AS connection_pct
FROM pg_stat_activity
"""

# -------------------------------------------------------------------------- seqscan
SEQSCAN = """
-- Tables dominated by sequential scans: either a missing index or an
-- over-selective query that reads a large table row by row.
SELECT
    s.schemaname                                            AS schema_name,
    s.relname                                               AS table_name,
    s.seq_scan,
    s.seq_tup_read,
    COALESCE(s.idx_scan, 0)                                 AS idx_scan,
    COALESCE(s.n_live_tup, 0)                               AS live_rows,
    ROUND(100.0 * s.seq_scan / NULLIF(s.seq_scan + COALESCE(s.idx_scan, 0), 0), 1) AS seq_scan_pct,
    ROUND(s.seq_tup_read::numeric / NULLIF(s.seq_scan, 0)) AS avg_rows_per_scan,
    pg_total_relation_size(s.relid)                         AS total_bytes
FROM pg_stat_user_tables AS s
WHERE s.seq_scan > 0
  AND COALESCE(s.n_live_tup, 0) >= %(seqscan_min_rows)s
  AND pg_total_relation_size(s.relid) >= %(min_table_bytes)s
ORDER BY s.seq_tup_read DESC
LIMIT %(top_n)s
"""
