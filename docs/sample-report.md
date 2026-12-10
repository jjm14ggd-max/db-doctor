# db-doctor report — PostgreSQL 16.2

| Field | Value |
| --- | --- |
| Tool | db-doctor 0.1.0 |
| Engine | PostgreSQL 16.2 |
| Target | 127.0.0.1:55432/postgres |
| Session user | postgres |
| Generated | 2026-12-11 01:39:10 +09:00 |
| Duration | 0.0s |
| Session | read-only |
| Score | **16/100 (F)** |
| Findings | 2 critical, 5 warning, 2 notice |

## Summary

| # | Check | Status | Findings | Key metric |
| ---: | --- | --- | ---: | --- |
| 1 | Locks & blocking | WARNING | 1 | longest wait 4.0s |
| 2 | Long-running transactions | WARNING | 2 | open/long sessions 4 |
| 3 | Index hygiene | WARNING | 3 | unused indexes 5 |
| 4 | Table bloat | CRITICAL | 2 | max bloat 76.4% |
| 5 | Buffer cache & connections | OK | 0 | cache hit 99.8% |
| 6 | Sequential scan hotspots | WARNING | 1 | hotspot tables 1 |

## 1. Locks & blocking — WARNING

*Sessions waiting on a lock, and the session that blocks them.*

### WARNING · 2 blocked sessions

2 sessions waiting on a lock; longest wait 4.0s, root blocker pid 20 (postgres, transaction open 4.0s, state idle in transaction). 1 independent lock chain.

| blocked pid | waiting | blocker pid | lock mode | object | blocker txn | blocker state | chain | blocked query |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 23 | 4.0s | 20 | ShareLock | xid 1071 | 4.0s | idle in transaction | 20 -> 23 | UPDATE dbdoc.orders SET status='c2' WHERE id=19999 |
| 26 | 3.0s | 23 | ShareLock | xid 1072 | 4.0s | active | 20 -> 23 -> 26 | UPDATE dbdoc.orders SET status='c3' WHERE id=19998 |

*2 row(s) shown.*

**Recommendation:** Work from the root blocker down: it is the only session that must change. Inspect it with SELECT * FROM pg_stat_activity WHERE pid = <pid>, then pg_cancel_backend(<pid>) to abort just its statement or pg_terminate_backend(<pid>) to end the session. Then remove the cause: keep transactions short, never wait for user input or an external API inside a transaction, and always take locks in the same order.

<details><summary>Metrics</summary>

- `blocked_sessions`: 2
- `lock_chains`: 1
- `max_wait_seconds`: 4.0s
- `root_blockers`: `[20]`

</details>

## 2. Long-running transactions — WARNING

*Transactions and statements that stay open too long, including idle-in-transaction.*

### WARNING · 3 sessions: long-running query

Oldest is pid 23 (postgres / no app name), open for 4.1s. A long statement holds its snapshot, competes for I/O and may be taken down by a statement_timeout or deploy restart anyway.

| pid | issue | state | txn age | state age | query age | user | app | query |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 23 | long running query | active | 4.1s | 4.0s | 4.0s | postgres | - | UPDATE dbdoc.orders SET status='c2' WHERE id=19999 |
| 25 | long running query | active | 3.5s | 3.5s | 3.5s | postgres | - | SELECT pg_sleep($1) |
| 26 | long running query | active | 3.0s | 3.0s | 3.0s | postgres | - | UPDATE dbdoc.orders SET status='c3' WHERE id=19998 |

*3 row(s) shown.*

**Recommendation:** Check the plan (EXPLAIN (ANALYZE, BUFFERS)), then look for a missing index, a bad row estimate or a batch job that should run in chunks. Consider statement_timeout for the application role.

### WARNING · 1 session: idle in transaction

Oldest is pid 20 (postgres / no app name), open for 4.1s. An idle transaction keeps its snapshot and row versions alive: VACUUM cannot clean up and every other session pays for it.

| pid | issue | state | txn age | state age | query age | user | app | query |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 20 | idle in transaction | idle in transaction | 4.1s | 4.1s | 4.1s | postgres | - | UPDATE dbdoc.orders SET status='c1' WHERE id=19999 |

*1 row(s) shown.*

**Recommendation:** Find the code path that opens a transaction and then waits (user input, HTTP call, sleep). Commit or roll back before the wait, and set idle_in_transaction_session_timeout as a safety net.

<details><summary>Metrics</summary>

- `sessions`: 4
- `oldest_xact_seconds`: 4.1s
- `by_issue`: `{'long running query': 3, 'idle in transaction': 1}`

</details>

## 3. Index hygiene — WARNING

*Unused, duplicate, prefix-redundant and invalid indexes.*

### WARNING · 1 duplicate index pair

These indexes have the same columns, operator classes and predicate. Every write pays for both, and only one can ever be chosen by the planner. Roughly 152 KB of write amplification.

| table | index | duplicates | size | definition |
| --- | --- | --- | --- | --- |
| orders | idx_orders_customer | idx_orders_customer_dup | 152 KB | CREATE INDEX idx_orders_customer ON dbdoc.orders USING btree (customer_id) |

*1 row(s) shown.*

**Recommendation:** Keep the one that backs a constraint or has the better name, then DROP INDEX CONCURRENTLY the other. Verify first with pg_stat_user_indexes.idx_scan.

### NOTICE · 5 unused indexes

5 index(es) have never served a read, holding 760 KB of disk and write cost. The counters have been collecting for 5 seconds, so an index is only truly unused if the workload has not changed recently (new feature, seasonal report, month-end job).

| table | index | scans | size | definition |
| --- | --- | --- | --- | --- |
| orders | idx_orders_customer | 0 | 152 KB | CREATE INDEX idx_orders_customer ON dbdoc.orders USING btree (customer_id) |
| orders | idx_orders_status | 0 | 152 KB | CREATE INDEX idx_orders_status ON dbdoc.orders USING btree (status) |
| orders | idx_orders_customer_status | 0 | 152 KB | CREATE INDEX idx_orders_customer_status ON dbdoc.orders USING btree (customer_id, status) |
| orders | idx_orders_created | 0 | 152 KB | CREATE INDEX idx_orders_created ON dbdoc.orders USING btree (created_at) |
| orders | idx_orders_customer_dup | 0 | 152 KB | CREATE INDEX idx_orders_customer_dup ON dbdoc.orders USING btree (customer_id) |

*5 row(s) shown.*

**Recommendation:** Confirm the index does not serve a rare but critical query (month-end report, admin screen), then DROP INDEX CONCURRENTLY. Re-check after one full business cycle.

### NOTICE · 2 prefix-redundant indexes

These non-unique indexes repeat the leading columns of a longer index on the same table, so the longer index already answers their lookups.

| table | redundant index | covered by | cols | covered cols | definition |
| --- | --- | --- | --- | --- | --- |
| orders | idx_orders_customer | idx_orders_customer_status | 1 | 2 | CREATE INDEX idx_orders_customer ON dbdoc.orders USING btree (customer_id) |
| orders | idx_orders_customer_dup | idx_orders_customer_status | 1 | 2 | CREATE INDEX idx_orders_customer_dup ON dbdoc.orders USING btree (customer_id) |

*2 row(s) shown.*

**Recommendation:** Drop the shorter index unless it is kept deliberately for a smaller index footprint or a hot index-only scan.

<details><summary>Metrics</summary>

- `invalid_count`: 0
- `duplicate_count`: 1
- `duplicate_wasted_bytes`: 152 KB
- `unused_count`: 5
- `unused_bytes`: 760 KB
- `prefix_count`: 2

</details>

## 4. Table bloat — CRITICAL

*Dead tuples and reclaimable space per table (estimate, no extension needed).*

### CRITICAL · 1 table with dead tuples

Worst is orders: 15,000 dead rows (60.0% of 10,000 live) still inside the table. Rows that survive vacuum passes almost always mean an old transaction or a replication slot is holding back the xmin horizon; if the table is simply vacuumed too rarely, the count only lags behind.

| table | size | live rows | dead rows | dead % | last autovacuum | last vacuum |
| --- | --- | --- | --- | --- | --- | --- |
| orders | 6.4 MB | 10,000 | 15,000 | 60.0 | - | - |

*1 row(s) shown.*

**Recommendation:** Find the oldest transaction (transactions check) or idle replication slot and end it, then VACUUM (VERBOSE) and watch 'tuples removed'. If the table is simply vacuumed too rarely, set autovacuum_vacuum_scale_factor = 0.02 and autovacuum_vacuum_threshold = 1000 for it.

### CRITICAL · 1 bloated table

Worst is orders: 667.0 heap pages against 157.0 expected from average row width (76.4% above), about 4.0 MB reclaimable inside the table. This is an estimate: toast, wide nullable columns or a low fillfactor read higher than reality.

| table | size | reclaimable | rows (est.) | heap pages | expected pages | bloat % |
| --- | --- | --- | --- | --- | --- | --- |
| orders | 6.4 MB | 4.0 MB | 5,000 | 667 | 157 | 76.4 |

*1 row(s) shown.*

**Recommendation:** VACUUM reuses this space for new rows; VACUUM FULL or pg_repack returns it to the filesystem (pg_repack does not take an exclusive lock). Re-check with pgstattuple before a maintenance window.

<details><summary>Metrics</summary>

- `tables_examined`: 1
- `dead_tuple_tables`: 1
- `bloated_tables`: 1
- `max_bloat_pct`: 76.4
- `max_dead_pct`: 60.0
- `total_dead_rows`: 15,000
- `reclaimable_bytes`: 4.0 MB

</details>

## 5. Buffer cache & connections — OK

*Cache hit ratio, temp-file spills and how close the instance is to max_connections.*

No findings (cache hit 99.8%).

<details><summary>Metrics</summary>

- `cache_hit_pct`: 99.8
- `block_accesses`: 107,692
- `shared_buffers_bytes`: 128 MB
- `database_bytes`: 14 MB
- `temp_files`: 0
- `temp_bytes`: 0 B
- `deadlocks`: 0
- `shared_buffers_pct_of_db`: 905.9
- `cold_tables`: 0
- `connection_pct`: 5.0
- `sessions`: 10
- `max_connections`: 100
- `shared_buffers`: 16384
- `effective_cache_size`: 524288
- `work_mem`: 4096

</details>

## 6. Sequential scan hotspots — WARNING

*Large tables where sequential scans dominate over index scans.*

### WARNING · 1 sequential-scan hotspot

1 table(s) are read mostly by full scan; 100,000 rows read that way in total. Worst is orders (85.7% of reads, 10,000 live rows, 6.4 MB).

| table | seq scans | index scans | seq % | live rows | rows/scan | size |
| --- | --- | --- | --- | --- | --- | --- |
| orders | 6 | 1 | 85.7 | 10,000 | 16,667 | 6.4 MB |

*1 row(s) shown.*

**Recommendation:** For each table decide which it is: a missing index for a selective predicate (add one and verify with EXPLAIN), or a genuinely bulk query where a seq scan is correct (leave it, but make sure it does not run on the primary in peak hours). A small 'rows/scan' means many short scans: check for OR conditions or a cast that disables the index. A rows/scan close to the table size means the query reads everything: add a WHERE clause or an index-only path.

<details><summary>Metrics</summary>

- `tables`: 1
- `flagged`: 1
- `total_seq_rows_read`: 100,000

</details>

---

Generated by [db-doctor](https://github.com/jjm14ggd-max/db-doctor) — read-only diagnostics. Bloat figures are estimates; verify before acting.
