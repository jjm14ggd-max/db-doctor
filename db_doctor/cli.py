"""Command line interface."""

from __future__ import annotations

import argparse
import os
import sys
from typing import Optional, Sequence

from db_doctor import __version__
from db_doctor import checks as registry
from db_doctor import engine as runner
from db_doctor.dsn import build_dsn, normalize_engine, parse_dsn
from db_doctor.errors import ConfigError, DbDoctorError
from db_doctor.models import Context, Thresholds
from db_doctor.render import render_report
from db_doctor.sqlset import export as export_sql

PROG = "db-doctor"
ENV_DSN = "DB_DOCTOR_DSN"
ENV_ENGINE = "DB_DOCTOR_ENGINE"

EPILOG = """exit codes:
  0  clean (notices only)      2  at least one critical finding
  1  warnings                  3+ usage, connection or query error

examples:
  db-doctor --dsn postgresql://app@db.internal:5432/orders
  db-doctor --dsn "$DSN" --checks locks,transactions --format markdown -o report.md
  db-doctor --engine mysql --dsn mysql://root@127.0.0.1:3306/shop --format json
  db-doctor --engine postgres --export-sql > diag.sql     # no database needed
"""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROG,
        description="Read-only diagnostics for PostgreSQL and MySQL: locks, long "
                    "transactions, index hygiene, bloat, cache and seq-scan hotspots.",
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"{PROG} {__version__}")

    connection = parser.add_argument_group("connection")
    connection.add_argument("--dsn", help=f"connection string (default: ${ENV_DSN})")
    connection.add_argument("--engine", help="postgres | mysql (inferred from the DSN scheme)")
    connection.add_argument("--host")
    connection.add_argument("--port", type=int)
    connection.add_argument("--user")
    connection.add_argument("--database")
    connection.add_argument("--connect-timeout", type=float, default=10.0, metavar="SECONDS")
    connection.add_argument("--statement-timeout", type=float, default=30.0, metavar="SECONDS",
                            help="per-statement cap so a check cannot hang (default: 30)")

    selection = parser.add_argument_group("checks")
    selection.add_argument("--checks", action="append", metavar="LIST",
                           help="comma separated: " + ",".join(registry.keys()) + " or all (default)")
    selection.add_argument("--list-checks", action="store_true", help="show available checks and exit")
    selection.add_argument("--top", type=int, default=10, metavar="N",
                           help="rows per finding table (default: 10)")

    output = parser.add_argument_group("output")
    output.add_argument("--format", choices=("table", "markdown", "json", "html"),
                        help="output format (default: table, or inferred from -o extension)")
    output.add_argument("-o", "--output", metavar="PATH", help="write the report to a file")
    output.add_argument("--color", choices=("auto", "always", "never"), default="auto")
    output.add_argument("--export-sql", action="store_true",
                        help="print the diagnostic SQL and exit without connecting")
    output.add_argument("--dry-run", action="store_true", help="alias for --export-sql")

    tuning = parser.add_argument_group("thresholds")
    tuning.add_argument("--lock-wait-threshold", type=float, metavar="SECONDS", default=5.0)
    tuning.add_argument("--long-query-threshold", type=float, metavar="SECONDS", default=60.0)
    tuning.add_argument("--long-xact-threshold", type=float, metavar="SECONDS", default=300.0)
    tuning.add_argument("--idle-in-xact-threshold", type=float, metavar="SECONDS", default=300.0)
    tuning.add_argument("--cache-hit-threshold", type=float, metavar="PCT", default=99.0)
    tuning.add_argument("--bloat-threshold", type=float, metavar="PCT", default=20.0)
    tuning.add_argument("--dead-tuple-threshold", type=float, metavar="PCT", default=10.0)
    tuning.add_argument("--seqscan-threshold", type=float, metavar="PCT", default=80.0)
    tuning.add_argument("--seqscan-min-rows", type=int, metavar="N", default=10000)
    tuning.add_argument("--min-table-size", type=int, metavar="BYTES", default=1024 * 1024,
                        help="ignore tables smaller than this (default: 1 MiB)")
    return parser


def thresholds_from(args: argparse.Namespace) -> Thresholds:
    return Thresholds(
        lock_wait_seconds=args.lock_wait_threshold,
        long_query_seconds=args.long_query_threshold,
        long_xact_seconds=args.long_xact_threshold,
        idle_in_xact_seconds=args.idle_in_xact_threshold,
        cache_hit_pct=args.cache_hit_threshold,
        bloat_pct=args.bloat_threshold,
        dead_tuple_pct=args.dead_tuple_threshold,
        seqscan_pct=args.seqscan_threshold,
        seqscan_min_rows=args.seqscan_min_rows,
        min_table_bytes=args.min_table_size,
        top_n=max(1, args.top),
    )


def resolve_dsn(args: argparse.Namespace):
    text = args.dsn or os.environ.get(ENV_DSN)
    engine = normalize_engine(args.engine or os.environ.get(ENV_ENGINE))
    if text:
        dsn = parse_dsn(text, engine)
        if args.host:
            dsn.host = args.host
        if args.port:
            dsn.port = args.port
        if args.user:
            dsn.user = args.user
        if args.database:
            dsn.database = args.database
        return dsn
    if not (args.host or args.engine or args.database or args.user):
        raise ConfigError(
            "no database given: pass --dsn (or set " + ENV_DSN + "), or use --export-sql."
        )
    return build_dsn(
        engine or "postgres",
        host=args.host or "",
        port=args.port or 0,
        user=args.user or "",
        password=None,
        database=args.database or "",
    )


def infer_format(args: argparse.Namespace) -> str:
    if args.format:
        return args.format
    if args.output:
        lowered = args.output.lower()
        if lowered.endswith((".md", ".markdown")):
            return "markdown"
        if lowered.endswith(".json"):
            return "json"
        if lowered.endswith((".html", ".htm")):
            return "html"
    return "table"


def _emit(text: str, output: Optional[str], kind: str = "report") -> None:
    if output:
        directory = os.path.dirname(os.path.abspath(output))
        if directory and not os.path.isdir(directory):
            os.makedirs(directory, exist_ok=True)
        with open(output, "w", encoding="utf-8") as handle:
            handle.write(text)
        print(f"{PROG}: {kind} written to {output}", file=sys.stderr)
    else:
        sys.stdout.write(text if text.endswith("\n") else text + "\n")


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.list_checks:
        print(registry.describe())
        return 0

    try:
        thresholds = thresholds_from(args)
        selected = registry.resolve(args.checks)
    except DbDoctorError as exc:
        print(f"{PROG}: error: {exc}", file=sys.stderr)
        return exc.exit_code

    if args.export_sql or args.dry_run:
        engine = normalize_engine(args.engine or os.environ.get(ENV_ENGINE)) or "postgres"
        ctx = Context(engine=engine, thresholds=thresholds, server_version="(offline)")
        _emit(export_sql(selected, ctx, runner.now_iso()), args.output, kind="SQL bundle")
        return 0

    color = {"auto": None, "always": True, "never": False}[args.color]
    connection = None
    try:
        dsn = resolve_dsn(args)
        from db_doctor.drivers import connect

        connection = connect(dsn, statement_timeout_s=args.statement_timeout,
                             connect_timeout_s=args.connect_timeout)
        if dsn.engine == "mysql":
            _ensure_mysql8(connection)
        report = runner.run(connection, selected, thresholds)
        _emit(render_report(report, infer_format(args), color), args.output)
        return runner.overall_exit_code(report)
    except DbDoctorError as exc:
        print(f"{PROG}: error: {exc}", file=sys.stderr)
        return exc.exit_code
    except KeyboardInterrupt:  # pragma: no cover
        print(f"{PROG}: interrupted", file=sys.stderr)
        return 130
    finally:
        if connection is not None:
            connection.close()


def _ensure_mysql8(connection) -> None:
    """MySQL 5.7 lacks performance_schema.data_lock_waits; say so clearly."""
    version = str((getattr(connection, "info", {}) or {}).get("server_version") or "")
    digits = "".join(ch for ch in version.split(".")[0] if ch.isdigit())
    major = int(digits) if digits else 0
    if 0 < major < 8:
        raise ConfigError(
            f"MySQL {version} is not supported: db-doctor needs MySQL 8.0+ "
            "(performance_schema.data_lock_waits)."
        )


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
