# Changelog

All notable changes to this project are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)
and the project adheres to [Semantic Versioning](https://semver.org/).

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
- 119 unit tests and 12 integration tests, including execution of every
  exported statement against a live PostgreSQL 16.2.
