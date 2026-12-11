# db-doctor as an MCP server

`db-doctor-mcp` puts the same read-only checks in front of an AI agent. It speaks
the Model Context Protocol over stdio, so Claude Desktop, Claude Code, Cursor or
any other MCP client can call it without a plugin, and it exposes four tools:

| Tool | What the agent gets | Writes? |
| --- | --- | --- |
| `diagnose_health` | The six checks, scored, as structured JSON plus a Markdown report | never |
| `explain_slow_query` | The execution plan of one SELECT with diagnosis points and the indexes that already exist | never (no `ANALYZE`) |
| `analyze_lock_tree` | The blocking tree: root blocker, chains, wait times, idle-in-transaction sessions | never |
| `generate_rca_draft` | An RCA draft built from measured evidence: hypotheses, confirmation SQL, mitigation checklist, gaps | never |

The design goal is not "let a model run SQL". It is the opposite: **the agent
gets the ten answers a DBA would look up by hand, and none of the ways to break
the database.** Every statement the server sends is either written by db-doctor
itself or validated by the guardrails below, the session is read-only, and
nothing that leaves the process is unmasked.

> Verified against **PostgreSQL 16.2**: 33 integration tests including 20 that
> drive the real stdio transport of a subprocess, plus one that drives the server
> with the official `mcp` Python SDK client. See [Verification](#verification).

---

## 1. Install and connect

```bash
pip install "db-doctor[postgres]"     # or .[mysql]; the MCP server itself has no dependencies
```

The server needs no MCP SDK at runtime - it implements the transport itself
(the SDK is used only in the interop test) - so installing db-doctor is enough.

### Claude Desktop

`~/Library/Application Support/Claude/claude_desktop_config.json` (macOS) or
`%APPDATA%\Claude\claude_desktop_config.json` (Windows):

```json
{
  "mcpServers": {
    "db-doctor": {
      "command": "db-doctor-mcp",
      "args": ["--dsn", "postgresql://dba@db.internal:5432/orders", "--statement-timeout", "15"]
    }
  }
}
```

With a profile file instead of a password in the config:

```json
{
  "mcpServers": {
    "db-doctor": {
      "command": "db-doctor-mcp",
      "args": ["--profiles", "/Users/me/.config/db-doctor/profiles.json"]
    }
  }
}
```

`db-doctor-mcp --dsn ... --print-config` prints the snippet for the exact
command line you used, which is the least error-prone way to write it.

### Claude Code

```bash
claude mcp add db-doctor -- db-doctor-mcp --dsn "$DATABASE_URL"
```

### Cursor

`.cursor/mcp.json` (project) or `~/.cursor/mcp.json` (global) takes the same
`mcpServers` object as Claude Desktop.

### A direct look, without a client

```bash
printf '%s\n' \
  '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"shell","version":"0"}}}' \
  '{"jsonrpc":"2.0","method":"notifications/initialized"}' \
  '{"jsonrpc":"2.0","id":2,"method":"tools/list"}' \
| db-doctor-mcp --dsn postgresql://app@db.internal:5432/orders --log-level ERROR
```

Two lines, one JSON object each, no `Content-Length` header - that is the whole
stdio transport. `examples/mcp/stdio-session.jsonl` is a recorded session.

### Flags

| Flag | Default | Meaning |
| --- | --- | --- |
| `--dsn` | `$DB_DOCTOR_DSN` | target used when a tool call does not name one |
| `--profiles PATH` | `$DB_DOCTOR_PROFILES`, `~/.config/db-doctor/profiles.json`, `/etc/db-doctor/profiles.json` | named connection strings |
| `--pin-target` | off | ignore `dsn_or_profile`: every call uses `--dsn` |
| `--statement-timeout` | 15 s | per-statement cap (`statement_timeout` / `MAX_EXECUTION_TIME`) |
| `--connect-timeout` | 10 s | TCP/login cap |
| `--max-rows` | 25 | rows per result table |
| `--log-level` | INFO | stderr only; stdout is the protocol |
| `--list-tools`, `--list-rules`, `--print-config` | - | inspect without starting the server |

---

## 2. The tools

Every tool returns MCP `content` (Markdown for the model to read) **and**
`structuredContent` (the same facts as JSON for a program). Markdown is what the
model quotes; the JSON is what a test asserts on.

### `diagnose_health`

```json
{"dsn_or_profile": "prod", "checks": ["locks", "indexes", "bloat"], "top": 5}
```

Runs the CLI's checks in the CLI's engine and returns the report: score, grade,
per-check status, findings with rows, metrics. The structured half adds
`target` (redacted), `target_source` (`argument`/`default`/`profile:prod`),
`exit_code` (the same 0/1/2 the CLI uses) and `statement_timeout_seconds`.

Output: [examples/mcp/diagnose-health.md](../examples/mcp/diagnose-health.md).

### `explain_slow_query`

```json
{"sql": "SELECT count(*) FROM orders WHERE payload LIKE '%needle%'"}
```

Validates the statement, then:

* PostgreSQL: `EXPLAIN (ANALYZE false, BUFFERS true, FORMAT JSON) <statement>`,
  retried without `BUFFERS` if the server refuses the combination;
* MySQL: `EXPLAIN FORMAT=JSON <statement>`.

It then walks the plan and reports:

* sequential scans on a table that is large **by its own statistics**, not only by
  the plan's row estimate - so `WHERE payload LIKE '%needle%'` on a 20 000 row
  table is a warning even though the estimate is one row;
* unindexed filters, with the columns taken from the plan's filter expression and
  checked against the indexes that already lead with them;
* nested loops driven by too many outer rows, sorts and hashes large enough to
  spill, materialised scans;
* the referenced tables' size, live rows, `seq_scan`/`idx_scan`, and their
  existing index definitions;
* what the plan cannot tell you (estimates, not measurements) and what to do next.

`ANALYZE` is refused by design: it executes the statement. There is no flag to
enable it.

Output: [examples/mcp/explain-slow-query.md](../examples/mcp/explain-slow-query.md),
raw plan: [examples/mcp/explain-slow-query-plan.json](../examples/mcp/explain-slow-query-plan.json).

### `analyze_lock_tree`

Returns `chains[]` with `root_pid`, `depth`, `wait_seconds`, `lock_mode`,
`object`, `also_blocked` and `nodes[]` (`pid`, `role` = root/relay/blocked,
`user`, `app`, `client`, `state`, `transaction_seconds`, `wait_seconds`, masked
`query`), plus `idle_in_transaction[]`, `summary.sessions_by_state`, and
`actions[]` naming the root blocker and the exact human command
(`pg_cancel_backend(<pid>)`, `pg_terminate_backend(<pid>)`, `KILL <id>`).

The server never cancels or terminates anything. `actions` is text for a person.

Output: [examples/mcp/lock-tree.md](../examples/mcp/lock-tree.md) - a real
three-level chain where the root is a session that went `idle in transaction`
while holding the row lock.

### `generate_rca_draft`

```json
{
  "symptoms": ["p99 latency 8s from 01:20", "checkout 500s", "deploy at 01:15"],
  "incident_window": "2026-12-11 01:15-01:35 +09:00",
  "service": "orders-service"
}
```

Collects, in one pass:

| Evidence | Source |
| --- | --- |
| server version, database, uptime, sessions, `max_connections` | `pg_stat_activity`, `pg_postmaster_start_time()` |
| session states and the longest query per state | `pg_stat_activity` |
| open transactions, idle-in-transaction, their wait event and query | `pg_stat_activity` |
| cache hit ratio, temp files/bytes, deadlocks, commits/rollbacks | `pg_stat_database` |
| wait events of active sessions | `pg_stat_activity` |
| checkpoints (timed vs requested) | `pg_stat_bgwriter` / `pg_stat_checkpointer` |
| largest tables read by full scans | `pg_stat_user_tables` |
| top statements by total time | `pg_stat_statements`, when installed |
| lock tree | the `analyze_lock_tree` collector |

Then it maps symptoms (Korean or English keywords: 락/느림/배포/커넥션/디스크/
메모리/에러) and measurements to hypotheses. Each hypothesis carries `basis`
(numbers with units), `against` (why it might be wrong), `confirm_sql`,
`mitigations` and `rollback`. Confidence is `high` only when a measurement
supports it directly: blocked sessions for lock contention, for example.

The Markdown draft has nine sections: summary to write, timeline, measured
evidence, ranked hypotheses, confirmation SQL, mitigation checklist, rollback,
prevention, and **"what this evidence cannot answer"** - which is where the tool
says that the window is not replayed, that no application metrics or deploy log
were read, and that counters are cumulative since `stats_reset`.

Output: [examples/mcp/rca-draft.md](../examples/mcp/rca-draft.md).

---

## 3. Safety model

### 3.1 SQL from the caller is validated before connecting

`explain_slow_query` is the only tool that accepts SQL. It is checked by
`db_doctor/guard.py` **before a connection is opened**:

| Rule | Refused example | Why |
| --- | --- | --- |
| one statement | `SELECT 1; DROP TABLE t` | stacking is how a read-only tool becomes a write |
| `SELECT`/`WITH`/`VALUES`/`TABLE` only | `DELETE ...`, `TRUNCATE`, `EXPLAIN ...` | the tool wraps its own `EXPLAIN` |
| no write/DDL/privilege keyword | `WITH x AS (DELETE ... RETURNING *) SELECT * FROM x` | data-modifying CTEs are still writes |
| no transaction or session control | `BEGIN`, `SET statement_timeout = 0` | the session settings are db-doctor's |
| no `SELECT ... INTO` | `SELECT * INTO copy FROM t` | writes a table |
| no row locking | `... FOR UPDATE`, `FOR SHARE` | turns a read into a lock holder |
| no side-effecting functions | `pg_sleep`, `pg_terminate_backend`, `nextval`, `setval`, `lo_import`, `dblink`, `pg_read_file`, advisory locks, `set_config` | sleeps, kills sessions, touches the filesystem, or takes locks |
| size and encoding limits | 20 000 characters, no NUL | keeps the parser and the log sane |

The check reads **tokens, not substrings**: `WHERE note = 'delete from orders'`
is allowed, and `WHERE query LIKE '%pg_sleep%'` is allowed, because a literal
cannot run anything. Comments are stripped (nested `/* */` included), literals and
dollar-quoted bodies are skipped, so `select ';'` is one statement.

### 3.2 The session is read-only and bounded

Independently of the guard, the connection is opened with:

```sql
SET statement_timeout = 15000;                 -- per call (--statement-timeout)
SET default_transaction_read_only = on;        -- PostgreSQL
SET idle_in_transaction_session_timeout = '60s';
SET lock_timeout = '10s';
SET application_name = 'db-doctor';
```

MySQL gets `SET SESSION TRANSACTION READ ONLY` plus `MAX_EXECUTION_TIME`. So even
SQL that slipped past the parser - a function whose body writes, a `query_to_xml`
argument - fails at the server rather than committing.

`diagnose_health` reports `read_only: true` from `current_setting('transaction_read_only')`;
that field is the evidence, not a claim.

### 3.3 Masking

Tool results are copied into a model's context and often into a chat log. Before
anything is returned:

* e-mails, Korean mobile numbers, resident registration numbers and card numbers
  (Luhn-checked, so an order id is not mangled) become `***`;
* values of columns named like secrets (`password`, `token`, `api_key`, `cvv`,
  `주민`, `계좌`, ...) become `***`;
* long strings are capped at 4 000 characters, so a plan cannot flood a context;
* the connection string is always `postgresql://user:********@host/db`.

This is defence for *leaving* data, not a compliance boundary: a column called
`nickname` is not masked. If a database must never expose personal data to a
model, point the server at a view, a replica with masked data, or a role that
cannot read the table.

### 3.4 Blast-radius controls

* `--pin-target` closes the "agent chooses the database" door. Without it, a tool
  call may name any DSN the process can reach - which is what a prompt injection
  would try. Use it whenever the server is attached to a client that reads
  untrusted content (tickets, email, PR comments).
* Profiles keep passwords out of client config; the file is read by the server,
  and a group/world-readable profile file logs a warning.
* The process prints nothing but JSON-RPC to stdout. `fd 1` is duplicated for the
  protocol and re-pointed at stderr, so a stray `print()` in library code turns
  into a log line instead of a protocol error the client dies on.
* No `resources`, no `prompts`, no `sampling`: the server cannot ask the model to
  do anything, and it cannot call back into the client.

### 3.5 What this does not protect against

* **An expensive read.** A `SELECT` can still be slow. `statement_timeout` bounds
  it, and `--max-rows` bounds the size, but a plan-only `EXPLAIN` of a 40-table
  join can take seconds to plan. Point it at a replica or leave the default
  timeout low.
* **Inference from legitimate data.** Masking is pattern-based; a report of table
  names, session users and query text is still internal information.
* **A malicious MCP client.** Anything that can spawn the process can pass any
  `--dsn` on the command line. MCP is a local subprocess boundary, not a
  multi-tenant one.

---

## 4. Profiles

`profiles.json` (mode `600`):

```json
{
  "prod": "postgresql://dba@prod-db.internal:5432/orders?sslmode=require",
  "staging": {"dsn": "postgresql://dba@stage-db:5432/orders", "statement_timeout": 5},
  "shop": {"dsn": "mysql://dba@shop-db:3306/shop", "connect_timeout": 3}
}
```

Resolution order for `dsn_or_profile`: connection string -> `DB_DOCTOR_PROFILE_<NAME>`
-> `profiles.json` -> `--dsn` / `DB_DOCTOR_DSN` when the argument is empty. An
unknown profile name lists the ones that exist; a name with spaces or quotes is
never passed to a parser as a DSN.

---

## 5. The RCA workflow

The tools are designed to be called in one order, and each one's result is
written to be quoted by a model that has to explain itself:

1. **`diagnose_health`** - what is wrong now, in the CLI's vocabulary, with a score.
2. **`analyze_lock_tree`** - if sessions hang: the root blocker, the chain, and
   whether an idle transaction is holding a snapshot.
3. **`explain_slow_query`** - the one statement that is slow: plan, missing index,
   and the indexes that already exist (so the model does not suggest a duplicate).
4. **`generate_rca_draft`** - evidence, hypotheses, confirmation SQL, checklist,
   rollback, gaps. A human writes the narrative and runs any change.

The split is deliberate: db-doctor measures, the model reasons, the human decides.
Nothing in the four tools cancels a query, kills a session, creates an index or
changes a setting - and every recommendation is text with the number that
justifies it.

---

## 6. Protocol conformance

| Aspect | Implementation |
| --- | --- |
| Transport | stdio, newline-delimited JSON-RPC 2.0 (no `Content-Length`) |
| Versions | `2025-06-18`, `2025-03-26`, `2024-11-05`; an unknown request version is answered with the latest supported |
| Methods | `initialize`, `ping`, `tools/list`, `tools/call`, `resources/list`, `resources/templates/list`, `prompts/list`, `logging/setLevel` |
| Notifications | `initialized`, `cancelled`, `progress`, `roots/list_changed` accepted; never answered |
| Tool result | `content[]` + `structuredContent` + `isError`; a tool failure is a result, never a protocol error |
| Protocol errors | `-32700` parse, `-32600` invalid request, `-32601` method not found, `-32602` invalid params (unknown tool or argument) |
| Cancellation | Not implemented mid-call: a tool call runs to completion or to `statement_timeout` |

Two independent clients test this: the hand-written one in
`tests/integration/test_mcp_stdio.py` (which asserts the bytes), and the official
SDK client in `tests/integration/test_mcp_sdk_interop.py`.

---

## 7. Verification

PostgreSQL **16.2**, `tests/integration/test_mcp_stdio.py` + `test_mcp_sdk_interop.py`:

```
33 passed        integration (12 CLI PostgreSQL + 20 MCP stdio + 1 SDK interop)
233 passed       unit tests
```

The MCP suite launches `python -m db_doctor.mcp` as a subprocess and asserts the
wire behaviour, then builds a sick schema of its own to call the tools on:

| Test | Asserts |
| --- | --- |
| handshake | `initialize` identity, capability, instructions; every stdout line parses as one JSON object |
| versions | `2024-11-05` echoed, unknown version falls back to the latest |
| errors | unknown method `-32601`, malformed JSON `-32700`, server survives both, `ping` still answers |
| `tools/list` | four tools, required arguments, `readOnlyHint: true` |
| `diagnose_health` | `engine=postgres`, `server_version=16.2`, score, six checks, `read_only: true` |
| `analyze_lock_tree` | a real 3-level chain, root pid identified, wait measured, e-mail in the blocked query masked to `***` |
| `explain_slow_query` | seq scan on a 20 000 row table, table statistics, existing indexes, `analyzed: false` |
| guardrails | `DELETE`, stacked statements, `pg_sleep`, `FOR UPDATE`, `SELECT INTO`, `TRUNCATE` refused with the right `rule`, no connection opened |
| masking | a password in the DSN never appears in any frame; `********` does |
| profiles | `dsn_or_profile: "it"` resolves from a file, unknown profile fails with the list |
| pinning | `--pin-target` refuses a caller-supplied DSN |
| timeout | the configured timeout is reported; a planning-heavy statement still returns |
| exit | clean exit 0 on EOF |

MySQL is the honest gap in this release: the MCP tools reuse the CLI's
MySQL queries (verified on 8.0.43 for 0.1.1) and add `EXPLAIN FORMAT=JSON`
parsing, but the MCP path itself has only been exercised against plan fixtures in
`tests/test_mcp_tools.py`, not a live MySQL server in this environment.

---

## 8. Limitations

* The RCA draft **does not replay the window**. It measures at call time and says
  so; historic metrics need a metrics store, not a database connection.
* `EXPLAIN` without `ANALYZE` shows estimates. `Rows Removed by Filter`, actual
  loops and real buffer counts are not available by design.
* `pg_stat_statements` is optional; without it, "which query" stays a hypothesis
  and the draft lists that as a gap.
* Bloat numbers are estimates, as in the CLI.
* Cancellation of an in-flight tool call is not implemented.
