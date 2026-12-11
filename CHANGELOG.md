# Changelog

All notable changes to this project are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)
and the project adheres to [Semantic Versioning](https://semver.org/).

## [0.2.0] — 2026-12-11

`db-doctor` becomes callable by an AI agent without giving that agent the ability
to write. The same checks, the same engine, a new read-only MCP surface.

### Added

- **`db-doctor-mcp`** — an MCP server over stdio (JSON-RPC 2.0, one object per
  line, implemented in the package so the runtime dependency count stays at 0).
  Speaks protocol versions `2025-06-18`, `2025-03-26` and `2024-11-05`, and has
  been driven by both a hand-written client and the official `mcp` Python SDK
  (`tests/integration/test_mcp_sdk_interop.py`).
- Four tools, all annotated `readOnlyHint: true`:
  - `diagnose_health(dsn_or_profile, checks, top)` — the six checks, scored, as
    Markdown and `structuredContent`, with the CLI's exit code.
  - `explain_slow_query(sql, dsn_or_profile)` — `EXPLAIN (ANALYZE false, BUFFERS,
    FORMAT JSON)` (MySQL: `EXPLAIN FORMAT=JSON`) with plan analysis: sequential
    scans judged by the table's own statistics, unindexed filters, wide nested
    loops, large sorts/hashes, and the indexes that already exist.
  - `analyze_lock_tree(dsn_or_profile)` — blocking tree with root blocker,
    root-first chains, relay sessions, wait times, lock mode/object, and
    idle-in-transaction sessions; `actions` names the pid and the `cancel` /
    `terminate` statement for a human.
  - `generate_rca_draft(symptoms, incident_window, dsn_or_profile, service)` —
    measured evidence (locks, transactions, cache, temp spills, deadlocks,
    connections, wait events, checkpoints, seq-scan hotspots, optional
    `pg_stat_statements`) plus ranked hypotheses with evidence for and against,
    confirmation SQL, a mitigation checklist, rollback notes and an explicit
    list of what the evidence cannot answer.
- `db_doctor/guard.py` — SQL guardrails applied **before a connection is opened**:
  one statement, `SELECT`/`WITH`/`VALUES`/`TABLE` only, no write/DDL/privilege or
  transaction-control keyword, no `SELECT INTO`, no `FOR UPDATE`/`FOR SHARE`, no
  side-effecting function (`pg_sleep*`, `pg_terminate_backend`, `nextval`,
  `setval`, `lo_import`, `dblink`, `pg_read_file`, advisory locks, `set_config`),
  20 000-character cap. Comments (nested too) and literals are parsed, not
  pattern-matched, so a literal `'delete from orders'` is fine.
- `db_doctor/pii.py` — masking of e-mails, Korean mobile numbers, resident
  registration numbers, Luhn-checked card numbers and secret-named columns, plus
  a 4 000-character cap per string.
- `db_doctor/profiles.py` — `dsn_or_profile` resolution from a DSN, an
  environment variable or `profiles.json` (mode 600, with a warning when it is
  group/world readable). `--pin-target` refuses any target supplied by a tool
  call, which closes the door a prompt injection would use.
- `--list-tools`, `--list-rules` and `--print-config` on `db-doctor-mcp`;
  `--statement-timeout` defaults to 15 s for agent calls.
- `examples/mcp/` — unedited output from PostgreSQL 16.2: a health report, an
  execution plan, a real three-level lock chain, an RCA draft for a made-up
  incident, and the raw JSON-RPC frames of the session that produced them
  (`examples/mcp/generate.py` regenerates all of it).
- `docs/mcp.md` — tool reference, client setup, guardrail table, threat model,
  protocol conformance and the limits.

### Changed

- The MCP server duplicates `fd 1` for protocol frames and points `fd 1` itself
  at stderr, so a stray `print()` in library code becomes a log line instead of a
  protocol error that disconnects the client.
- `explain_slow_query` refuses a statement before dialling the database, so a
  rejected statement cannot even cause a connection attempt.

### Verification

- 233 unit tests and 33 integration tests against PostgreSQL 16.2 (12 CLI +
  20 MCP stdio + 1 official-SDK interop).
- Lock chain, sequential scan, idle-in-transaction session, masked e-mail and a
  DSN password are asserted end to end through the stdio transport.
- MySQL: the MCP tools reuse the CLI's MySQL queries and add `EXPLAIN FORMAT=JSON`
  parsing, but the MCP path has only been exercised against plan fixtures in this
  release, not a live MySQL server.

## [0.1.1] — 2026-12-11

Verified the MySQL path against a real MySQL 8.0.43 server and fixed what the
run exposed. No PostgreSQL behaviour changed.

### Fixed

- `cache`: `Innodb_deadlocks` is not a status variable on MySQL 8.0.43, so the
  deadlock metric was silently always 0. The check falls back to the error-1213
  counter in `performance_schema.events_errors_summary_global_by_error`.
- `indexes`: the unused-index query counted `COUNT_STAR`, which includes write
  I/O; it now counts `COUNT_FETCH` (reads only) and reports the counter window
  (`Uptime`) as `stats_age_seconds`. MySQL reports now show the index columns
  instead of a size and definition that MySQL does not expose.
- `transactions`: the MySQL query started from `information_schema.INNODB_TRX`,
  so long-running `SELECT`s (report queries, dumps, `SELECT SLEEP()`) never
  appeared. It now starts from `PROCESSLIST` and left-joins `INNODB_TRX`, while
  still reporting idle-in-transaction sessions.
- `seqscan`: MySQL reports `full_scans_est` (full-scan row reads ÷ table rows)
  instead of an `avg_rows_per_scan` that was hard-coded to 1.
- `locks`: the MySQL query now returns `blocker_xact_seconds` from `INNODB_TRX`,
  so the report no longer says "transaction open 0s".
- Recommendations are engine-aware: MySQL reports no longer suggest
  `DROP INDEX CONCURRENTLY`, `pg_stat_user_indexes`, `EXPLAIN (ANALYZE, BUFFERS)`,
  `VACUUM` or `idle_in_transaction_session_timeout`.

### Added

- `--format html`: a single self-contained page (inline CSS, no JavaScript, no
  external assets, dark-mode and print aware) for postmortem docs, tickets and
  mail. `-o report.html` picks it up from the extension, like `.md` and `.json`.
- `examples/sample-report-pg.md`, `examples/sample-report-pg.html`,
  `examples/sample-report-mysql.md` and `examples/sample-report-mysql.html`:
  unedited output of the six checks run against a real PostgreSQL 16.2 and a
  real MySQL 8.0.43, so the report format can be read before installing
  anything.
- `tests/test_render.py`: three tests for the HTML renderer (structure,
  escaping of page content, numeric column alignment).
- `tests/integration/test_mysql.py`: 10 integration tests against a real MySQL
  8.0.43 (three-level lock chain, idle transaction, long query, deadlock, unused/
  duplicate/prefix index, `DATA_FREE` bloat, full-scan hotspot, execution of all
  10 exported statements, CLI markdown/JSON).

## [0.1.0] — 2026-12-11

First public release.

### Added

- Six read-only checks: `locks`, `transactions`, `indexes`, `bloat`, `cache`,
  `seqscan`.
- PostgreSQL 13+ support (verified against 16.2) through psycopg 3 or psycopg2.
- MySQL 8.0+ support through PyMySQL, mysql-connector-python or MySQLdb.
- Terminal, Markdown and JSON report formats, plus a 100-point score with a
  letter grade.
- `--export-sql` / `--dry-run`: print the exact statements with thresholds baked
  in, without connecting to a database.
- Session safety: read-only session, `statement_timeout`, `lock_timeout`,
  password redaction in every message and report.
- Exit codes suitable for CI gating (0 clean, 1 warning, 2 critical, 4–6 errors).
- Per-rule thresholds on the command line (`--lock-wait-threshold`, …).
- 119 unit tests, 12 PostgreSQL integration tests and 10 MySQL integration
  tests, including execution of every exported statement against live
  PostgreSQL 16.2 and MySQL 8.0.43 servers.
