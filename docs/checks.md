# Checks reference

Every check is one or more read-only queries plus a judgement rule. This page
documents what each one reads, how the severity is decided, and what the
recommendation assumes. Thresholds are the flags listed in the README.

## `locks` — Locks & blocking

**Reads:** `pg_locks` + `pg_stat_activity` + `pg_blocking_pids()` (PostgreSQL);
`performance_schema.data_lock_waits` joined to `data_locks` and `threads` (MySQL).

PostgreSQL returns one row per (blocked session, blocker) pair with the lock
mode, the object (relation, or `xid …` for row locks that wait on a transaction
id), and the wait time from `waitstart` (PostgreSQL 14+; on 13 the blocked
query's start time is used). db-doctor then walks the pairs into chains, root
blocker first, so the output reads like the stack you would draw on a whiteboard:

```
pid 8231 (etl, txn 12m)  ←  pid 8240 (app, 3.4s)  ←  pid 8241 (app, 1.1s)
```

**Severity:** notice below `--lock-wait-threshold`, warning at or above it,
critical at 6× the threshold (30s by default). A short wait on a busy OLTP
system is normal; a half-minute wait is an outage for the user behind it.

**Recommendation:** act on the root blocker only. `pg_cancel_backend()` ends a
statement, `pg_terminate_backend()` ends a session; on MySQL, `KILL <id>`. Then
remove the cause: short transactions, no user input or HTTP calls inside a
transaction, consistent lock ordering.

> An `idle in transaction` session holding a row lock is the most common root
> blocker. The `transactions` check will also flag it.

## `transactions` — Long-running transactions

**Reads:** `pg_stat_activity` filtered by age (PostgreSQL);
`information_schema.INNODB_TRX` joined to `PROCESSLIST` (MySQL).

Three issues are distinguished:

| Issue | Condition | Why it hurts |
| --- | --- | --- |
| `long running query` | Active statement older than the query threshold | Holds a snapshot, competes for I/O, gets killed by the next deploy anyway |
| `idle in transaction` | Transaction open, no statement running | Blocks `VACUUM` from removing anything newer than its snapshot, blocks DDL, holds row locks |
| `open transaction` | Transaction older than the transaction threshold | Same, without a visible running statement |

**Severity:** warning at the threshold; critical at 5× for queries and at one
hour for idle/open transactions.

**MySQL note.** MySQL has no `idle in transaction` state: an InnoDB transaction
with no statement running is just `COMMAND='Sleep'`. The MySQL query therefore
starts from `information_schema.PROCESSLIST` and left-joins `INNODB_TRX`, so it
sees both long statements that hold no InnoDB transaction (a report `SELECT`, a
`mysqldump`, `SELECT SLEEP()`) and lock-holding sessions that are idle. The
safety net is `wait_timeout` / `interactive_timeout`; there is no
`idle_in_transaction_session_timeout`, and `max_execution_time` only caps
`SELECT`s.

**Recommendation:** find the code path and fix the transaction scope. Add
`idle_in_transaction_session_timeout` to the application role as a safety net
once the code is fixed — not before, or you will kill sessions that were merely
slow.

## `indexes` — Index hygiene

Four independent findings:

**Unused** (`idx_scan = 0` on PostgreSQL, `COUNT_FETCH = 0` on MySQL). Excludes
primary keys, unique indexes, indexes backing a constraint, extension-owned
indexes and (on MySQL) indexes whose first column backs a foreign key. The
message reports how long the counters have been collecting, because a fresh
instance has no history. On MySQL `COUNT_STAR` is the wrong counter — it counts
write I/O as well, so a write-only index (or the primary key of a table that is
only `UPDATE`d) looks "used"; `COUNT_FETCH` counts reads only.

**Duplicate.** Two indexes on the same table with the same columns, operator
classes, sort options and predicate (PostgreSQL), or the same column list
(MySQL). One of them can never be chosen by the planner, so every write pays
twice.

**Prefix-redundant.** A non-unique index whose columns are a leading prefix of
another index on the same table: `(customer_id)` is covered by
`(customer_id, status)` for lookups on `customer_id`. Not always wrong — a
narrower index is smaller and can serve an index-only scan better — so this is a
notice, not a warning.

**Invalid** (PostgreSQL only). `indisvalid = false`: normally a failed
`CREATE INDEX CONCURRENTLY`. The index is maintained on every write and ignored
by the planner, which is the worst of both worlds. Severity: critical.

**Severity:** invalid → critical; duplicates → warning; unused → notice, or
warning once the unused indexes add up to 1 GiB or more; prefix → notice.

## `bloat` — Table bloat

**Reads:** `pg_class` + `pg_stats` + `pg_stat_user_tables` (PostgreSQL);
`information_schema.TABLES` (MySQL).

The PostgreSQL estimate computes the pages the live rows *should* occupy:

```
expected_pages = reltuples × (avg_row_width + 24) / (block_size − 24)
bloat_pct      = (relpages − expected_pages) / relpages
reclaimable    = max(relpages − expected_pages, 0) × block_size
```

where `avg_row_width` is the sum of `pg_stats.avg_width` for the table. It needs
no extension and no table scan, but it is an estimate: toast columns, wide
nullable attributes, a low `fillfactor`, compressed or encrypted columns all
push it up. `pgstattuple` is the reference when the number drives a decision.

The dead-tuple finding uses `n_dead_tup`, which PostgreSQL only refreshes when a
vacuum/analyze pass reports. A non-zero value therefore means "dead rows a
vacuum pass could not remove (or has just counted)" — usually an old
transaction, a prepared transaction or an idle replication slot holding back the
xmin horizon.

**Severity:** dead tuples → warning at `--dead-tuple-threshold` (10%),
critical at 40%. Bloat → notice at 20%, warning at 2×, critical at 75%.
On MySQL, `DATA_FREE` is space InnoDB will reuse, so it is always a notice: it
affects disk footprint, not query speed.

**Recommendation:** `VACUUM` reuses the space internally; `VACUUM FULL` or
`pg_repack` returns it to the filesystem (the latter without an exclusive lock).
`OPTIMIZE TABLE` on MySQL rebuilds the table and needs free space equal to it.

## `cache` — Buffer cache & connections

**Reads:** `pg_stat_database`, `pg_statio_user_tables`, `pg_settings`,
`pg_stat_activity` (PostgreSQL); `performance_schema.global_status`,
`global_variables`, `table_io_waits_summary_by_table` (MySQL).

Reports the database-wide hit ratio, the tables with the most physical reads,
temp-file volume (sorts and hashes spilling to disk), deadlocks, and how close
the instance is to `max_connections`. Shared buffers are compared with the
database size so the ratio has context: 99.9% on a 200 GB database with 128 MB of
buffers is still a problem.

On MySQL the deadlock count comes from the `Innodb_deadlocks` status variable
when the server has it, and otherwise from the error-1213 counter in
`performance_schema.events_errors_summary_global_by_error` — `Innodb_deadlocks`
is absent on MySQL 8.0.43 even though the 8.0 manual lists it.

**Severity:** hit ratio below `--cache-hit-threshold` (99%) → warning, below
90% → critical. Connections at 80% of `max_connections` → warning, at 95% →
critical. More than 1 GiB of temp files → notice.

**Recommendation:** size the cache to the hot working set (not to the database),
fix the queries that scan the cold tables, and pool connections before adding
`max_connections`.

## `seqscan` — Sequential scan hotspots

**Reads:** `pg_stat_user_tables` (PostgreSQL) or
`performance_schema.table_io_waits_summary_by_index_usage` (MySQL).

Flags tables above `--seqscan-min-rows` and `--min-table-size` where sequential
scans are at least `--seqscan-threshold` of all scans. Both engines count
differently — PostgreSQL counts scan executions, MySQL counts full-scan row
reads — and the message says so.

`rows/scan` is the diagnostic detail: **a value close to the table size** means
each scan reads everything (a missing `WHERE`, a report query, a bad plan);
**a small value** means many short scans (often an `OR`, a type mismatch or a
function wrapping the indexed column, which disables the index).

MySQL does not publish scan executions, only row reads, so `rows/scan` cannot be
computed there. The MySQL report shows **`full scans (est.)`** = full-scan row
reads ÷ table row count instead: 4.0 means the table was read end to end about
four times since the instance started.

**Severity:** warning; critical when the flagged tables have read 10⁹ rows in
total or a single table has read 5 × 10⁸.

**Recommendation:** decide per table — add the index a selective predicate
needs, or accept the scan and move the bulk query off peak hours. A sequential
scan is not a bug; an unexplained one is.
