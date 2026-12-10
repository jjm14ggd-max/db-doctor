"""Diagnostic SQL for MySQL 8.0 (performance_schema / information_schema).

Every statement is read-only. Column names match the PostgreSQL variants so
that the check code is engine-agnostic.
"""

# --------------------------------------------------------------------------- locks
LOCKS = """
-- Blocking sessions from the InnoDB lock-wait graph (MySQL 8.0+).
SELECT
    pt.PROCESSLIST_ID                                       AS blocked_pid,
    pt.PROCESSLIST_USER                                     AS blocked_user,
    COALESCE(pt.PROCESSLIST_DB, '')                         AS blocked_db,
    COALESCE(pt.PROCESSLIST_HOST, '')                       AS blocked_client,
    COALESCE(pt.PROCESSLIST_STATE, '')                      AS blocked_state,
    COALESCE(pt.PROCESSLIST_INFO, '')                       AS blocked_query,
    COALESCE(pt.PROCESSLIST_TIME, 0)                        AS wait_seconds,
    bpt.PROCESSLIST_ID                                      AS blocker_pid,
    COALESCE(bpt.PROCESSLIST_USER, '')                      AS blocker_user,
    COALESCE(bpt.PROCESSLIST_HOST, '')                      AS blocker_client,
    COALESCE(bpt.PROCESSLIST_STATE, '')                     AS blocker_state,
    COALESCE(bpt.PROCESSLIST_INFO, '')                      AS blocker_query,
    COALESCE(bpt.PROCESSLIST_TIME, 0)                       AS blocker_seconds,
    -- How long the blocker's own transaction has been open: the number that says
    -- whether it is a normal short write or the thing that must be ended.
    COALESCE(TIMESTAMPDIFF(SECOND, bt.trx_started, NOW()), 0) AS blocker_xact_seconds,
    dl.LOCK_TYPE                                            AS lock_type,
    dl.LOCK_MODE                                            AS lock_mode,
    CONCAT(COALESCE(dl.OBJECT_SCHEMA, ''), '.', COALESCE(dl.OBJECT_NAME, '')) AS relation
FROM performance_schema.data_lock_waits AS w
JOIN performance_schema.data_locks AS dl
  ON dl.OBJECT_INSTANCE_BEGIN = w.REQUESTING_OBJECT_INSTANCE_BEGIN
LEFT JOIN performance_schema.threads AS pt
  ON pt.THREAD_ID = w.REQUESTING_THREAD_ID
LEFT JOIN performance_schema.threads AS bpt
  ON bpt.THREAD_ID = w.BLOCKING_THREAD_ID
LEFT JOIN information_schema.INNODB_TRX AS bt
  ON bt.trx_mysql_thread_id = bpt.PROCESSLIST_ID
ORDER BY wait_seconds DESC
LIMIT %(top_n)s
"""

# --------------------------------------------------------------------- transactions
TRANSACTIONS = """
-- Open InnoDB transactions and long-running statements.
-- PROCESSLIST is the driving table: a long SELECT (report, mysqldump, SELECT SLEEP)
-- has no INNODB_TRX row, so starting from INNODB_TRX loses the most common runaway
-- statement. Idle-in-transaction sessions appear as COMMAND='Sleep' with a live
-- INNODB_TRX row, which is why Sleep is not filtered out here.
SELECT
    p.ID                                                    AS pid,
    p.USER                                                  AS `user`,
    ''                                                      AS app,
    COALESCE(p.HOST, '')                                    AS client,
    COALESCE(p.DB, '')                                      AS `database`,
    COALESCE(p.STATE, '')                                   AS state,
    ''                                                      AS wait,
    COALESCE(TIMESTAMPDIFF(SECOND, t.trx_started, NOW()), 0) AS xact_seconds,
    COALESCE(p.TIME, 0)                                     AS state_seconds,
    COALESCE(p.TIME, 0)                                     AS query_seconds,
    LEFT(COALESCE(p.INFO, ''), 240)                         AS query,
    COALESCE(t.trx_rows_locked, 0)                          AS trx_rows_locked,
    COALESCE(t.trx_rows_modified, 0)                        AS trx_rows_modified,
    CASE
        WHEN t.trx_id IS NULL THEN 'long running query'
        WHEN COALESCE(p.INFO, '') = '' THEN 'idle in transaction'
        WHEN COALESCE(p.TIME, 0) > %(long_query_seconds)s THEN 'long running query'
        ELSE 'open transaction'
    END                                                     AS issue
FROM information_schema.PROCESSLIST AS p
LEFT JOIN information_schema.INNODB_TRX AS t
  ON t.trx_mysql_thread_id = p.ID
WHERE p.COMMAND <> 'Daemon'
  AND (
        (t.trx_id IS NOT NULL
         AND (TIMESTAMPDIFF(SECOND, t.trx_started, NOW()) > %(long_xact_seconds)s
              OR (COALESCE(p.INFO, '') = '' AND COALESCE(p.TIME, 0) > %(idle_in_xact_seconds)s)
              OR (COALESCE(p.INFO, '') <> '' AND COALESCE(p.TIME, 0) > %(long_query_seconds)s)))
     OR (t.trx_id IS NULL
         AND COALESCE(p.INFO, '') <> ''
         AND COALESCE(p.TIME, 0) > %(long_query_seconds)s)
  )
ORDER BY GREATEST(COALESCE(TIMESTAMPDIFF(SECOND, t.trx_started, NOW()), 0),
                  COALESCE(p.TIME, 0)) DESC
LIMIT %(top_n)s
"""

# -------------------------------------------------------------------------- indexes
INDEXES_UNUSED = """
-- Secondary indexes that have never served a read since the instance started.
-- COUNT_FETCH counts index reads only; COUNT_STAR would also count writes, so a
-- write-only index (or the primary key of a table being updated) looks "used".
SELECT
    ius.OBJECT_SCHEMA                                       AS schema_name,
    ius.OBJECT_NAME                                         AS table_name,
    ius.INDEX_NAME                                          AS index_name,
    ius.COUNT_FETCH                                         AS index_scans,
    (
        SELECT CAST(VARIABLE_VALUE AS UNSIGNED)
        FROM performance_schema.global_status
        WHERE VARIABLE_NAME = 'Uptime'
    )                                                       AS stats_age_seconds,
    (
        SELECT GROUP_CONCAT(s.COLUMN_NAME ORDER BY s.SEQ_IN_INDEX SEPARATOR ', ')
        FROM information_schema.STATISTICS AS s
        WHERE s.TABLE_SCHEMA = ius.OBJECT_SCHEMA
          AND s.TABLE_NAME = ius.OBJECT_NAME
          AND s.INDEX_NAME = ius.INDEX_NAME
    )                                                       AS columns,
    (
        SELECT s.NON_UNIQUE
        FROM information_schema.STATISTICS AS s
        WHERE s.TABLE_SCHEMA = ius.OBJECT_SCHEMA
          AND s.TABLE_NAME = ius.OBJECT_NAME
          AND s.INDEX_NAME = ius.INDEX_NAME
        LIMIT 1
    )                                                       AS non_unique
FROM performance_schema.table_io_waits_summary_by_index_usage AS ius
WHERE ius.INDEX_NAME IS NOT NULL
  AND ius.INDEX_NAME <> 'PRIMARY'
  AND ius.COUNT_FETCH = 0
  AND ius.OBJECT_SCHEMA NOT IN ('mysql', 'performance_schema', 'sys', 'information_schema')
  -- never report an index that backs a foreign key: InnoDB needs it
  AND NOT EXISTS (
        SELECT 1
        FROM information_schema.STATISTICS AS s
        JOIN information_schema.KEY_COLUMN_USAGE AS k
          ON k.CONSTRAINT_SCHEMA = s.TABLE_SCHEMA
         AND k.TABLE_NAME = s.TABLE_NAME
         AND k.COLUMN_NAME = s.COLUMN_NAME
         AND k.REFERENCED_TABLE_NAME IS NOT NULL
        WHERE s.TABLE_SCHEMA = ius.OBJECT_SCHEMA
          AND s.TABLE_NAME = ius.OBJECT_NAME
          AND s.INDEX_NAME = ius.INDEX_NAME
          AND s.SEQ_IN_INDEX = 1
  )
ORDER BY ius.OBJECT_SCHEMA, ius.OBJECT_NAME, ius.INDEX_NAME
LIMIT %(top_n)s
"""

INDEXES_DUPLICATE = """
-- Indexes with an identical column list on the same table.
WITH idx AS (
    SELECT
        TABLE_SCHEMA,
        TABLE_NAME,
        INDEX_NAME,
        GROUP_CONCAT(COLUMN_NAME ORDER BY SEQ_IN_INDEX SEPARATOR ',') AS columns,
        MAX(NON_UNIQUE)                                       AS non_unique
    FROM information_schema.STATISTICS
    GROUP BY TABLE_SCHEMA, TABLE_NAME, INDEX_NAME
)
SELECT
    a.TABLE_SCHEMA                                          AS schema_name,
    a.TABLE_NAME                                            AS table_name,
    a.INDEX_NAME                                            AS index_name,
    b.INDEX_NAME                                            AS duplicate_of,
    a.columns                                               AS columns,
    a.non_unique
FROM idx AS a
JOIN idx AS b
  ON a.TABLE_SCHEMA = b.TABLE_SCHEMA
 AND a.TABLE_NAME = b.TABLE_NAME
 AND a.INDEX_NAME < b.INDEX_NAME
 AND a.columns = b.columns
WHERE a.TABLE_SCHEMA NOT IN ('mysql', 'performance_schema', 'sys', 'information_schema')
ORDER BY a.TABLE_SCHEMA, a.TABLE_NAME, a.INDEX_NAME
LIMIT %(top_n)s
"""

INDEXES_PREFIX = """
-- Non-unique indexes whose columns are a leading prefix of another index.
WITH idx AS (
    SELECT
        TABLE_SCHEMA,
        TABLE_NAME,
        INDEX_NAME,
        GROUP_CONCAT(COLUMN_NAME ORDER BY SEQ_IN_INDEX SEPARATOR ',') AS columns,
        COUNT(*)                                                AS column_count,
        MAX(NON_UNIQUE)                                         AS non_unique
    FROM information_schema.STATISTICS
    GROUP BY TABLE_SCHEMA, TABLE_NAME, INDEX_NAME
)
SELECT
    a.TABLE_SCHEMA                                          AS schema_name,
    a.TABLE_NAME                                            AS table_name,
    a.INDEX_NAME                                            AS index_name,
    b.INDEX_NAME                                            AS superset_index,
    a.column_count                                          AS prefix_columns,
    b.column_count                                          AS superset_columns,
    a.columns                                               AS columns
FROM idx AS a
JOIN idx AS b
  ON a.TABLE_SCHEMA = b.TABLE_SCHEMA
 AND a.TABLE_NAME = b.TABLE_NAME
 AND a.INDEX_NAME <> b.INDEX_NAME
 AND a.non_unique = 1
 AND a.column_count < b.column_count
 AND b.columns LIKE CONCAT(a.columns, ',%%')
WHERE a.TABLE_SCHEMA NOT IN ('mysql', 'performance_schema', 'sys', 'information_schema')
ORDER BY a.TABLE_SCHEMA, a.TABLE_NAME, a.INDEX_NAME
LIMIT %(top_n)s
"""

# ---------------------------------------------------------------------------- bloat
# MySQL has no dead-tuple counter exposed in information_schema; DATA_FREE is
# the allocated-but-unused space reported by InnoDB (fragmentation estimate).
BLOAT = """
-- Table and index fragmentation estimate from InnoDB space accounting.
SELECT
    t.TABLE_SCHEMA                                          AS schema_name,
    t.TABLE_NAME                                            AS table_name,
    t.ENGINE                                                AS engine,
    t.TABLE_ROWS                                            AS estimated_rows,
    t.DATA_LENGTH + t.INDEX_LENGTH                          AS total_bytes,
    t.DATA_LENGTH                                           AS data_bytes,
    t.INDEX_LENGTH                                          AS index_bytes,
    t.DATA_FREE                                             AS free_bytes,
    ROUND(100.0 * t.DATA_FREE
          / NULLIF(t.DATA_LENGTH + t.INDEX_LENGTH + t.DATA_FREE, 0), 1) AS bloat_pct,
    ROUND(t.DATA_LENGTH / NULLIF(t.TABLE_ROWS, 0))          AS avg_row_bytes,
    t.UPDATE_TIME
FROM information_schema.TABLES AS t
WHERE t.TABLE_TYPE = 'BASE TABLE'
  AND t.TABLE_SCHEMA NOT IN ('mysql', 'performance_schema', 'sys', 'information_schema')
  AND t.DATA_LENGTH + t.INDEX_LENGTH >= %(min_table_bytes)s
ORDER BY t.DATA_FREE DESC
LIMIT %(top_n)s
"""

# ---------------------------------------------------------------------------- cache
CACHE_STATUS = """
-- Buffer pool and temp-table counters (raw values; ratios are computed in Python).
SELECT
    VARIABLE_NAME                                           AS name,
    VARIABLE_VALUE                                          AS value
FROM performance_schema.global_status
WHERE VARIABLE_NAME IN (
    'Innodb_buffer_pool_read_requests', 'Innodb_buffer_pool_reads',
    'Innodb_buffer_pool_pages_free', 'Innodb_buffer_pool_pages_total',
    'Innodb_buffer_pool_pages_data', 'Innodb_buffer_pool_wait_free',
    'Created_tmp_disk_tables', 'Created_tmp_tables',
    'Threads_connected', 'Threads_running',
    'Table_open_cache_hits', 'Table_open_cache_misses',
    'Uptime'
)
UNION ALL
-- Deadlock counter. Innodb_deadlocks is not present in every 8.0 release
-- (absent in 8.0.43), so fall back to the error-1213 counter in
-- performance_schema, which is recorded whether or not the status variable exists.
SELECT
    'Innodb_deadlocks'                                      AS name,
    CAST(COALESCE(
        (SELECT VARIABLE_VALUE FROM performance_schema.global_status
          WHERE VARIABLE_NAME = 'Innodb_deadlocks'),
        (SELECT SUM(SUM_ERROR_RAISED)
           FROM performance_schema.events_errors_summary_global_by_error
          WHERE ERROR_NUMBER = 1213),
        0) AS CHAR)                                         AS value
"""

CACHE_VARIABLES = """
-- Server variables that explain the counters above.
SELECT
    VARIABLE_NAME                                           AS name,
    VARIABLE_VALUE                                          AS value
FROM performance_schema.global_variables
WHERE VARIABLE_NAME IN (
    'innodb_buffer_pool_size', 'max_connections', 'innodb_buffer_pool_instances',
    'table_open_cache', 'innodb_flush_log_at_trx_commit', 'version'
)
ORDER BY VARIABLE_NAME
"""

CACHE_TABLES = """
-- Tables whose reads come mostly from disk (InnoDB logical reads are not
-- per-table in MySQL, so this ranks total read operations instead).
SELECT
    OBJECT_SCHEMA                                           AS schema_name,
    OBJECT_NAME                                             AS table_name,
    SUM(COUNT_READ)                                         AS read_ops,
    SUM(COUNT_FETCH)                                        AS fetch_ops
FROM performance_schema.table_io_waits_summary_by_table
GROUP BY OBJECT_SCHEMA, OBJECT_NAME
ORDER BY read_ops DESC
LIMIT %(top_n)s
"""

# -------------------------------------------------------------------------- seqscan
SEQSCAN = """
-- Tables read mostly through full scans. INDEX_NAME IS NULL in
-- performance_schema means "no index": a full table scan. MySQL reports row
-- read operations here, not scan executions like PostgreSQL.
WITH scan AS (
    SELECT OBJECT_SCHEMA, OBJECT_NAME, COUNT_READ AS scan_reads
    FROM performance_schema.table_io_waits_summary_by_index_usage
    WHERE INDEX_NAME IS NULL
),
idx AS (
    SELECT OBJECT_SCHEMA, OBJECT_NAME, SUM(COUNT_READ) AS index_reads
    FROM performance_schema.table_io_waits_summary_by_index_usage
    WHERE INDEX_NAME IS NOT NULL
    GROUP BY OBJECT_SCHEMA, OBJECT_NAME
)
SELECT
    s.OBJECT_SCHEMA                                         AS schema_name,
    s.OBJECT_NAME                                           AS table_name,
    s.scan_reads                                            AS seq_scan,
    s.scan_reads                                            AS seq_tup_read,
    COALESCE(i.index_reads, 0)                              AS idx_scan,
    COALESCE(t.TABLE_ROWS, 0)                               AS live_rows,
    ROUND(100.0 * s.scan_reads / NULLIF(s.scan_reads + COALESCE(i.index_reads, 0), 0), 1) AS seq_scan_pct,
    -- MySQL exposes row read operations, not scan executions, so this is an
    -- estimate of how many times the whole table was read, not rows per scan.
    ROUND(1.0 * s.scan_reads / NULLIF(t.TABLE_ROWS, 0), 1)  AS full_scans_est,
    COALESCE(t.DATA_LENGTH + t.INDEX_LENGTH, 0)             AS total_bytes
FROM scan AS s
LEFT JOIN idx AS i
  ON i.OBJECT_SCHEMA = s.OBJECT_SCHEMA AND i.OBJECT_NAME = s.OBJECT_NAME
LEFT JOIN information_schema.TABLES AS t
  ON t.TABLE_SCHEMA = s.OBJECT_SCHEMA AND t.TABLE_NAME = s.OBJECT_NAME
WHERE COALESCE(t.TABLE_ROWS, 0) >= %(seqscan_min_rows)s
  AND s.OBJECT_SCHEMA NOT IN ('mysql', 'performance_schema', 'sys', 'information_schema')
ORDER BY s.scan_reads DESC
LIMIT %(top_n)s
"""
