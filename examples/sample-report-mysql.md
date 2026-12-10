# db-doctor report — MySQL 8.0.43

| Field | Value |
| --- | --- |
| Tool | db-doctor 0.1.1 |
| Engine | MySQL 8.0.43 |
| Target | workspace:3307/shop |
| Session user | dba@127.0.0.1 |
| Generated | 2026-12-11 07:52:51 +09:00 |
| Duration | 0.1s |
| Session | read-only |
| Score | **42/100 (F)** |
| Findings | 1 critical, 4 warning, 3 notice |

## Summary

| # | Check | Status | Findings | Key metric |
| ---: | --- | --- | ---: | --- |
| 1 | Locks & blocking | CRITICAL | 1 | longest wait 6.0s |
| 2 | Long-running transactions | WARNING | 2 | open/long sessions 5 |
| 3 | Index hygiene | WARNING | 3 | unused indexes 5 |
| 4 | Table bloat | NOTICE | 1 | max bloat 80.7% |
| 5 | Buffer cache & connections | OK | 0 | cache hit 99.8% |
| 6 | Sequential scan hotspots | WARNING | 1 | hotspot tables 1 |

## 1. Locks & blocking — CRITICAL

*Sessions waiting on a lock, and the session that blocks them.*

### CRITICAL · 2 blocked sessions

2 sessions waiting on a lock; longest wait 6.0s, root blocker pid 12 (root, transaction open 6.0s, state unknown). 1 independent lock chain.

| blocked pid | waiting | blocker pid | lock mode | object | blocker txn | blocker state | chain | blocked query |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 16 | 6.0s | 12 | X,REC_NOT_GAP | shop.orders | 6.0s | - | 12 -> 16 | UPDATE orders SET status = 'mid' WHERE id = 900001 |
| 18 | 6.0s | 16 | X,REC_NOT_GAP | shop.orders | 6.0s | updating | 12 -> 16 -> 18 | UPDATE orders SET status = 'leaf' WHERE id = 900002 |

*2 row(s) shown.*

**Recommendation:** Work from the root blocker down: it is the only session that must change. Inspect it in performance_schema.threads / SHOW PROCESSLIST, then KILL <id> once you are sure it is not a long write you need. Then remove the cause: keep transactions short, never wait for user input or an external API inside a transaction, and always take locks in the same order.

<details><summary>Metrics</summary>

- `blocked_sessions`: 2
- `lock_chains`: 1
- `max_wait_seconds`: 6.0s
- `root_blockers`: `[12]`

</details>

## 2. Long-running transactions — WARNING

*Transactions and statements that stay open too long, including idle-in-transaction.*

### WARNING · 3 sessions: long-running query

Oldest is pid 16 (root / no app name), open for 6.0s. A long statement holds its snapshot, competes for I/O and may be taken down by a statement_timeout or deploy restart anyway.

| pid | issue | state | txn age | state age | query age | user | app | query |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 16 | long running query | updating | 6.0s | 6.0s | 6.0s | root | - | UPDATE orders SET status = 'mid' WHERE id = 900001 |
| 18 | long running query | updating | 6.0s | 6.0s | 6.0s | root | - | UPDATE orders SET status = 'leaf' WHERE id = 900002 |
| 15 | long running query | User sleep | 0.0s | 6.0s | 6.0s | root | - | SELECT SLEEP(45) |

*3 row(s) shown.*

**Recommendation:** Check the plan (EXPLAIN / EXPLAIN ANALYZE), then look for a missing index, a bad row estimate (ANALYZE TABLE) or a batch job that should run in chunks. max_execution_time caps SELECTs; innodb_lock_wait_timeout caps lock waits.

### WARNING · 2 sessions: idle in transaction

Oldest is pid 12 (root / no app name), open for 6.0s. An idle transaction keeps its row locks and undo alive: purge cannot catch up, other sessions wait on its locks and every DML keeps its old row versions. PostgreSQL calls this 'idle in transaction'; MySQL has no separate state, so an idle InnoDB transaction is only visible here.

| pid | issue | state | txn age | state age | query age | user | app | query |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 12 | idle in transaction | - | 6.0s | 6.0s | 6.0s | root | - | - |
| 14 | idle in transaction | - | 6.0s | 6.0s | 6.0s | root | - | - |

*2 row(s) shown.*

**Recommendation:** Find the code path that opens a transaction and then waits (user input, HTTP call, sleep). Commit or roll back before the wait, turn autocommit back on for the connection, and cap the damage with wait_timeout / interactive_timeout (MySQL has no idle_in_transaction_session_timeout).

<details><summary>Metrics</summary>

- `sessions`: 5
- `oldest_xact_seconds`: 6.0s
- `by_issue`: `{'long running query': 3, 'idle in transaction': 2}`

</details>

## 3. Index hygiene — WARNING

*Unused, duplicate, prefix-redundant and invalid indexes.*

### WARNING · 1 duplicate index pair

These indexes have the same columns, operator classes and predicate. Every write pays for both, and only one can ever be chosen by the planner.

| table | index | duplicates | columns |
| --- | --- | --- | --- |
| orders | idx_orders_customer | idx_orders_customer_dup | customer_id |

*1 row(s) shown.*

**Recommendation:** Keep the one that backs a constraint or has the better name, then ALTER TABLE ... DROP INDEX the other (INDEX online DDL does not block writes on 8.0). Verify first with performance_schema.table_io_waits_summary_by_index_usage, dropping one index at a time.

### NOTICE · 5 unused indexes

5 index(es) have never served a read. The counters have been collecting for 42 seconds, so an index is only truly unused if the workload has not changed recently (new feature, seasonal report, month-end job).

| table | index | columns | reads |
| --- | --- | --- | --- |
| orders | idx_orders_amount | amount | 0 |
| orders | idx_orders_amount_status | amount, status | 0 |
| orders | idx_orders_created | created_at | 0 |
| orders | idx_orders_customer | customer_id | 0 |
| orders | idx_orders_customer_dup | customer_id | 0 |

*5 row(s) shown.*

**Recommendation:** Confirm the index does not serve a rare but critical query (month-end report, admin screen), then ALTER TABLE ... DROP INDEX (or make it INVISIBLE first). Re-check after one full business cycle.

### NOTICE · 1 prefix-redundant index

These non-unique indexes repeat the leading columns of a longer index on the same table, so the longer index already answers their lookups.

| table | redundant index | covered by | cols | covered cols | columns |
| --- | --- | --- | --- | --- | --- |
| orders | idx_orders_amount | idx_orders_amount_status | 1 | 2 | amount |

*1 row(s) shown.*

**Recommendation:** Drop the shorter index unless it is kept deliberately for a smaller index footprint or a hot index-only scan.

<details><summary>Metrics</summary>

- `invalid_count`: 0
- `duplicate_count`: 1
- `duplicate_wasted_bytes`: 0 B
- `unused_count`: 5
- `unused_bytes`: 0 B
- `prefix_count`: 1

</details>

## 4. Table bloat — NOTICE

*Dead tuples and reclaimable space per table (estimate, no extension needed).*

### NOTICE · 3 bloated tables

Worst is bloat_demo: 23 MB free inside the tablespace (80.7%). InnoDB reuses this space for new rows, so it is disk footprint rather than query speed.

| table | size | free inside | rows (est.) | free % | last update |
| --- | --- | --- | --- | --- | --- |
| bloat_demo | 5.5 MB | 23 MB | 19,760 | 80.7 | - |
| order_items | 4.5 MB | 4.0 MB | 80,184 | 47.0 | - |
| events | 8.5 MB | 3.0 MB | 59,644 | 26.1 | - |

*3 row(s) shown.*

**Recommendation:** Only rebuild when the disk saving matters: OPTIMIZE TABLE (or ALTER TABLE ... ENGINE=InnoDB) needs free space equal to the table and blocks writes unless run with online DDL. A plain DELETE does not return space to the filesystem.

<details><summary>Metrics</summary>

- `tables_examined`: 4
- `dead_tuple_tables`: 0
- `bloated_tables`: 3
- `max_bloat_pct`: 80.7
- `max_dead_pct`: 0.0
- `total_dead_rows`: 0
- `reclaimable_bytes`: 0 B

</details>

## 5. Buffer cache & connections — OK

*Cache hit ratio, temp-file spills and how close the instance is to max_connections.*

No findings (cache hit 99.8%).

<details><summary>Metrics</summary>

- `cache_hit_pct`: 99.8
- `read_requests`: 1,739,541
- `physical_reads`: 2,697
- `buffer_pool_bytes`: 256 MB
- `temp_disk_tables`: 1
- `temp_tables`: 12
- `deadlocks`: 1
- `connection_pct`: 4.6
- `sessions`: 7
- `max_connections`: 151
- `top_read_tables`: `[{'table': 'shop.events', 'read_ops': 120000}, {'table': 'shop.bloat_demo', 'read_ops': 80001}, {'table': 'shop.orders', 'read_ops': 7}, {'table': 'mysql.schemata', 'read_ops': 0}, {'table': 'performance_schema.table_io_waits_summary_by_table', 'read_ops': 0}]`

</details>

## 6. Sequential scan hotspots — WARNING

*Large tables where sequential scans dominate over index scans.*

### WARNING · 1 sequential-scan hotspot

1 table(s) are read mostly by full scan; 120,000 rows read that way in total. Worst is events (100.0% of reads, 59,644 live rows, 8.5 MB). MySQL counts full-scan row reads here, not scan executions, so the absolute numbers are not comparable with a PostgreSQL report; 'full scans (est.)' is those row reads divided by the table's row count.

| table | full-scan rows | index rows | seq % | live rows | full scans (est.) | size |
| --- | --- | --- | --- | --- | --- | --- |
| events | 120,000 | 0 | 100.0 | 59,644 | 2 | 8.5 MB |

*1 row(s) shown.*

**Recommendation:** For each table decide which it is: a missing index for a selective predicate (add one and verify with EXPLAIN), or a genuinely bulk query where a seq scan is correct (leave it, but make sure it does not run on the primary in peak hours). A high 'full scans (est.)' on a big table means the same rows are read end to end over and over: find the query (performance_schema digest) and give it an index or a WHERE clause.

<details><summary>Metrics</summary>

- `tables`: 3
- `flagged`: 1
- `total_seq_rows_read`: 120,000

</details>

---

Generated by [db-doctor](https://github.com/jjm14ggd-max/db-doctor) — read-only diagnostics. Bloat figures are estimates; verify before acting.
