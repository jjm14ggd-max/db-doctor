# db-doctor report — PostgreSQL 16.2

| Field | Value |
| --- | --- |
| Tool | db-doctor 0.2.0 |
| Engine | PostgreSQL 16.2 |
| Target | 127.0.0.1:55432/db_doctor_it |
| Session user | postgres |
| Generated | 2026-12-11 09:22:23 +09:00 |
| Duration | 0.1s |
| Session | read-only |
| Score | **60/100 (D)** |
| Findings | 1 critical, 2 warning, 2 notice |

## Summary

| # | Check | Status | Findings | Key metric |
| ---: | --- | --- | ---: | --- |
| 1 | Locks & blocking | OK | 0 | longest wait 0.0s |
| 2 | Long-running transactions | OK | 0 | open/long sessions 0 |
| 3 | Index hygiene | WARNING | 2 | unused indexes 5 |
| 4 | Table bloat | CRITICAL | 2 | max bloat 38.0% |
| 5 | Buffer cache & connections | OK | 0 | cache hit 100.0% |
| 6 | Sequential scan hotspots | WARNING | 1 | hotspot tables 2 |

## 1. Locks & blocking — OK

*Sessions waiting on a lock, and the session that blocks them.*

No findings (longest wait 0.0s).

<details><summary>Metrics</summary>

- `blocked_sessions`: 0
- `max_wait_seconds`: 0.0s

</details>

## 2. Long-running transactions — OK

*Transactions and statements that stay open too long, including idle-in-transaction.*

No findings (open/long sessions 0).

<details><summary>Metrics</summary>

- `sessions`: 0
- `oldest_xact_seconds`: 0.0s

</details>

## 3. Index hygiene — WARNING

*Unused, duplicate, prefix-redundant and invalid indexes.*

### WARNING · 2 duplicate index pairs

These indexes have the same columns, operator classes and predicate. Every write pays for both, and only one can ever be chosen by the planner. Roughly 368 KB of write amplification.

| table | index | duplicates | size | definition |
| --- | --- | --- | --- | --- |
| orders | idx_demo_customer | idx_demo_customer_dup | 216 KB | CREATE INDEX idx_demo_customer ON mcp_demo.orders USING btree (customer_id) |
| orders | idx_mcp_customer | idx_mcp_customer_dup | 152 KB | CREATE INDEX idx_mcp_customer ON db_doctor_mcp_it.orders USING btree (customer_id) |

*2 row(s) shown.*

**Recommendation:** Keep the one that backs a constraint or has the better name, then DROP INDEX CONCURRENTLY the other. Verify first with pg_stat_user_indexes.idx_scan.

### NOTICE · 5 unused indexes

5 index(es) have never served a read, holding 960 KB of disk and write cost. The counters have been collecting for 14 seconds, so an index is only truly unused if the workload has not changed recently (new feature, seasonal report, month-end job).

| table | index | scans | size | definition |
| --- | --- | --- | --- | --- |
| orders | idx_demo_status | 0 | 224 KB | CREATE INDEX idx_demo_status ON mcp_demo.orders USING btree (status) |
| orders | idx_demo_customer | 0 | 216 KB | CREATE INDEX idx_demo_customer ON mcp_demo.orders USING btree (customer_id) |
| orders | idx_demo_customer_dup | 0 | 216 KB | CREATE INDEX idx_demo_customer_dup ON mcp_demo.orders USING btree (customer_id) |
| orders | idx_mcp_status | 0 | 152 KB | CREATE INDEX idx_mcp_status ON db_doctor_mcp_it.orders USING btree (status) |
| orders | idx_mcp_customer_dup | 0 | 152 KB | CREATE INDEX idx_mcp_customer_dup ON db_doctor_mcp_it.orders USING btree (customer_id) |

*5 row(s) shown.*

**Recommendation:** Confirm the index does not serve a rare but critical query (month-end report, admin screen), then DROP INDEX CONCURRENTLY. Re-check after one full business cycle.

<details><summary>Metrics</summary>

- `invalid_count`: 0
- `duplicate_count`: 2
- `duplicate_wasted_bytes`: 368 KB
- `unused_count`: 5
- `unused_bytes`: 960 KB
- `prefix_count`: 0

</details>

## 4. Table bloat — CRITICAL

*Dead tuples and reclaimable space per table (estimate, no extension needed).*

### CRITICAL · 1 table with dead tuples

Worst is orders: 10,001 dead rows (50.0% of 10,004 live) still inside the table. Rows that survive vacuum passes almost always mean an old transaction or a replication slot is holding back the xmin horizon; if the table is simply vacuumed too rarely, the count only lags behind.

| table | size | live rows | dead rows | dead % | last autovacuum | last vacuum |
| --- | --- | --- | --- | --- | --- | --- |
| orders | 9.1 MB | 10,004 | 10,001 | 50.0 | - | - |

*1 row(s) shown.*

**Recommendation:** Find the oldest transaction (transactions check) or idle replication slot and end it, then VACUUM (VERBOSE) and watch 'tuples removed'. If the table is simply vacuumed too rarely, set autovacuum_vacuum_scale_factor = 0.02 and autovacuum_vacuum_threshold = 1000 for it.

### NOTICE · 2 bloated tables

Worst is orders: 1,000.0 heap pages against 634.0 expected from average row width (36.6% above), about 2.9 MB reclaimable inside the table (5.0 MB across all flagged tables). This is an estimate: toast, wide nullable columns or a low fillfactor read higher than reality.

| table | size | reclaimable | rows (est.) | heap pages | expected pages | bloat % |
| --- | --- | --- | --- | --- | --- | --- |
| orders | 9.1 MB | 2.9 MB | 20,002 | 1,000 | 634 | 36.6 |
| orders | 6.6 MB | 2.2 MB | 13,336 | 729 | 452 | 38.0 |

*2 row(s) shown.*

**Recommendation:** VACUUM reuses this space for new rows; VACUUM FULL or pg_repack returns it to the filesystem (pg_repack does not take an exclusive lock). Re-check with pgstattuple before a maintenance window.

<details><summary>Metrics</summary>

- `tables_examined`: 2
- `dead_tuple_tables`: 1
- `bloated_tables`: 2
- `max_bloat_pct`: 38.0
- `max_dead_pct`: 50.0
- `total_dead_rows`: 10,001
- `reclaimable_bytes`: 5.0 MB

</details>

## 5. Buffer cache & connections — OK

*Cache hit ratio, temp-file spills and how close the instance is to max_connections.*

No findings (cache hit 100.0%).

<details><summary>Metrics</summary>

- `cache_hit_pct`: 100.0
- `block_accesses`: 383,774
- `shared_buffers_bytes`: 128 MB
- `database_bytes`: 35 MB
- `temp_files`: 0
- `temp_bytes`: 0 B
- `deadlocks`: 0
- `shared_buffers_pct_of_db`: 367.1
- `cold_tables`: 0
- `connection_pct`: 1.0
- `sessions`: 6
- `max_connections`: 100
- `shared_buffers`: 16384
- `effective_cache_size`: 524288
- `work_mem`: 4096

</details>

## 6. Sequential scan hotspots — WARNING

*Large tables where sequential scans dominate over index scans.*

### WARNING · 2 sequential-scan hotspots

2 table(s) are read mostly by full scan; 120,012 rows read that way in total. Worst is orders (100.0% of reads, 10,004 live rows, 9.1 MB).

| table | seq scans | index scans | seq % | live rows | rows/scan | size |
| --- | --- | --- | --- | --- | --- | --- |
| orders | 5 | 0 | 100.0 | 10,004 | 24,002 | 9.1 MB |
| events | 1 | 0 | 100.0 | 60,000 | 0 | 12 MB |

*2 row(s) shown.*

**Recommendation:** For each table decide which it is: a missing index for a selective predicate (add one and verify with EXPLAIN), or a genuinely bulk query where a seq scan is correct (leave it, but make sure it does not run on the primary in peak hours). A small 'rows/scan' means many short scans: check for OR conditions or a cast that disables the index. A rows/scan close to the table size means the query reads everything: add a WHERE clause or an index-only path.

<details><summary>Metrics</summary>

- `tables`: 2
- `flagged`: 2
- `total_seq_rows_read`: 120,012

</details>

---

Generated by [db-doctor](https://github.com/jjm14ggd-max/db-doctor) — read-only diagnostics. Bloat figures are estimates; verify before acting.
