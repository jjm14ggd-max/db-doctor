## Lock wait tree — postgres 16.2

- target: `postgresql://postgres@127.0.0.1:55432/db_doctor_it`
- blocked sessions: **2**, chains: 1, longest wait: 2.0s
- idle in transaction: 1
- sessions by state: active=2, idle in transaction=1

### Chains

**root pid 86 → pid 90** (depth 2, waited 1.5s on mcp_demo.orders ExclusiveLock)

also waiting behind the same root: pid 88

● pid 86 [root] - (postgres, idle in transaction, txn 2s)
   `UPDATE mcp_demo.orders SET status = 'held' WHERE id = 1`
  └─ pid 88 [relay] - (postgres, active, txn 2s, wait 2.0s)
     `UPDATE mcp_demo.orders SET status = 'w1' WHERE id = 1`
    └─ pid 90 [blocked] - (postgres, active, wait 1.5s)
       `UPDATE mcp_demo.orders SET status = 'w2' WHERE id = 1`

### Idle in transaction

| pid | app | user | idle s | txn s | query |
| ---: | --- | --- | ---: | ---: | --- |
| 86 | - | postgres | 2.0 | 2.0 | `UPDATE mcp_demo.orders SET status = 'held' WHERE id = 1` |

### What to do

- Root blocker pid 86: transaction open 2s, state 'idle in transaction'. Inspect it with SELECT * FROM pg_stat_activity WHERE pid = 86;
- If it must go: pg_cancel_backend(86) aborts only its current statement; pg_terminate_backend(86) ends the session and rolls its transaction back. Start with cancel, and never terminate an autovacuum worker or a walsender.
- Then remove the cause: keep transactions short, never wait for a human or an external API inside a transaction, and touch tables in a consistent order.

### Notes

- Waits can disappear between this query and the next: re-run before acting.
- db-doctor never cancels or terminates a session; the SQL below is for a human.
