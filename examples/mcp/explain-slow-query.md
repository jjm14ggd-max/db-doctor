## Execution plan — postgres (estimated, not executed)

- target: `postgresql://postgres@127.0.0.1:55432/db_doctor_it`
- statement: `SELECT count(*) FROM mcp_demo.orders WHERE payload LIKE '%needle%'`
- nodes: 2, largest estimate: 1 rows, total cost: 1250.0
- costliest node: Aggregate

### Diagnosis points

1. **WARNING** `Seq Scan on orders` — full scan of orders: about 20,002 rows read, ~1 of them survive the filter
   - Consider an index leading with payload on orders, or a composite index matching the filter and ORDER BY. Verify with EXPLAIN after ANALYZE, and create it CONCURRENTLY.

### Referenced tables

| table | est. rows | size | seq scans | index scans |
| --- | ---: | ---: | ---: | ---: |
| orders | 20,002 | 9.1 MB | 5 | 0 |

### Existing indexes

- `orders` `idx_demo_customer` — CREATE INDEX idx_demo_customer ON mcp_demo.orders USING btree (customer_id)
- `orders` `idx_demo_customer_dup` — CREATE INDEX idx_demo_customer_dup ON mcp_demo.orders USING btree (customer_id)
- `orders` `idx_demo_status` — CREATE INDEX idx_demo_status ON mcp_demo.orders USING btree (status)
- `orders` `orders_pkey` — CREATE UNIQUE INDEX orders_pkey ON mcp_demo.orders USING btree (id)

### Notes

- EXPLAIN without ANALYZE: 'Plan Rows' and costs are planner estimates, not measurements.
- ANALYZE is refused on purpose: it executes the statement on the server.
- BUFFERS is requested, but PostgreSQL fills the buffer counters only when ANALYZE runs; this plan carries no I/O numbers.

### Next

- Run diagnose_health with checks=['seqscan','indexes'] on the same target.
- Run ANALYZE on the table, then explain again: estimates change after statistics.
- If the plan looks fine but the query is slow, call analyze_lock_tree: it may be waiting, not scanning.
- For the same statement's real mean time, read pg_stat_statements (mean_exec_time, shared_blks_read, temp_blks_written) if the extension is installed.
