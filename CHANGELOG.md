# Changelog

All notable changes to this project are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)
and the project adheres to [Semantic Versioning](https://semver.org/).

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
