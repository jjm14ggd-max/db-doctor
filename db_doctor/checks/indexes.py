"""Index hygiene: unused, duplicate, prefix-redundant and invalid indexes."""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

from db_doctor.checks.base import Check, integer, number
from db_doctor.models import (
    SEVERITY_CRITICAL,
    SEVERITY_NOTICE,
    SEVERITY_WARNING,
    Context,
    Finding,
    QuerySpec,
)
from db_doctor.sql import mysql as my_sql
from db_doctor.sql import postgres as pg_sql
from db_doctor.sql import render
from db_doctor.util import fmt_age, fmt_bytes, fmt_number, plural

UNUSED_COLUMNS = (
    ("table_name", "table"),
    ("index_name", "index"),
    ("index_scans", "scans"),
    ("index_bytes", "size"),
    ("definition", "definition"),
)

INVALID_COLUMNS = (
    ("table_name", "table"),
    ("index_name", "index"),
    ("index_bytes", "size"),
    ("definition", "definition"),
)

DUPLICATE_COLUMNS = (
    ("table_name", "table"),
    ("index_name", "index"),
    ("duplicate_of", "duplicates"),
    ("index_bytes", "size"),
    ("definition", "definition"),
)

PREFIX_COLUMNS = (
    ("table_name", "table"),
    ("index_name", "redundant index"),
    ("superset_index", "covered by"),
    ("prefix_columns", "cols"),
    ("superset_columns", "covered cols"),
    ("definition", "definition"),
)

WASTED_WARNING_BYTES = 1024 ** 3  # 1 GiB of unused indexes is worth a warning

# MySQL has no per-index size or DDL definition in the catalogs, but it does
# expose the index columns, which is what a DBA needs to judge the index.
MYSQL_UNUSED_COLUMNS = (
    ("table_name", "table"),
    ("index_name", "index"),
    ("columns", "columns"),
    ("index_scans", "reads"),
)

MYSQL_DUPLICATE_COLUMNS = (
    ("table_name", "table"),
    ("index_name", "index"),
    ("duplicate_of", "duplicates"),
    ("columns", "columns"),
)

MYSQL_PREFIX_COLUMNS = (
    ("table_name", "table"),
    ("index_name", "redundant index"),
    ("superset_index", "covered by"),
    ("prefix_columns", "cols"),
    ("superset_columns", "covered cols"),
    ("columns", "columns"),
)


class IndexesCheck(Check):
    key = "indexes"
    title = "Index hygiene"
    purpose = "Unused, duplicate, prefix-redundant and invalid indexes."

    def queries(self, ctx: Context) -> List[QuerySpec]:
        if ctx.engine == "postgres":
            specs = [
                QuerySpec("unused", "Indexes with idx_scan = 0 since stats reset.",
                          render(pg_sql.INDEXES_UNUSED, ctx)),
                QuerySpec("duplicate", "Index pairs with identical columns and predicate.",
                          render(pg_sql.INDEXES_DUPLICATE, ctx)),
                QuerySpec("prefix", "Non-unique indexes covered by a longer index.",
                          render(pg_sql.INDEXES_PREFIX, ctx)),
                QuerySpec("invalid", "Indexes left invalid by a failed concurrent build.",
                          render(pg_sql.INDEXES_INVALID, ctx)),
            ]
        else:
            specs = [
                QuerySpec("unused", "Indexes with zero reads in performance_schema.",
                          render(my_sql.INDEXES_UNUSED, ctx)),
                QuerySpec("duplicate", "Indexes with an identical column list.",
                          render(my_sql.INDEXES_DUPLICATE, ctx)),
                QuerySpec("prefix", "Non-unique indexes covered by a longer index.",
                          render(my_sql.INDEXES_PREFIX, ctx)),
            ]
        return specs

    def analyze(self, rows: Dict[str, List[dict]], ctx: Context) -> Tuple[List[Finding], Dict[str, Any]]:
        findings: List[Finding] = []
        metrics: Dict[str, Any] = {}

        invalid = rows.get("invalid", [])
        if invalid:
            findings.append(Finding(
                severity=SEVERITY_CRITICAL,
                title=plural(len(invalid), "invalid index", "invalid indexes"),
                message=("An invalid index is still maintained on every INSERT/UPDATE but "
                         "ignored by the planner: pure write overhead, and any query that "
                         "relies on it silently runs without it."),
                recommendation=("Drop and rebuild them with CREATE INDEX CONCURRENTLY "
                                "(REINDEX INDEX CONCURRENTLY on PostgreSQL 12+). A failed "
                                "concurrent build is the usual cause; check the server log."),
                columns=INVALID_COLUMNS,
                rows=invalid[: max(1, ctx.thresholds.top_n)],
            ))
        metrics["invalid_count"] = len(invalid)

        duplicates = rows.get("duplicate", [])
        if duplicates:
            wasted = 0
            for row in duplicates:
                wasted += integer(row, "duplicate_bytes") or integer(row, "index_bytes")
            if ctx.engine == "postgres":
                duplicate_fix = ("Keep the one that backs a constraint or has the better name, "
                                 "then DROP INDEX CONCURRENTLY the other. Verify first with "
                                 "pg_stat_user_indexes.idx_scan.")
            else:
                duplicate_fix = ("Keep the one that backs a constraint or has the better name, "
                                 "then ALTER TABLE ... DROP INDEX the other (INDEX online DDL "
                                 "does not block writes on 8.0). Verify first with "
                                 "performance_schema.table_io_waits_summary_by_index_usage, "
                                 "dropping one index at a time.")
            findings.append(Finding(
                severity=SEVERITY_WARNING,
                title=plural(len(duplicates), "duplicate index pair"),
                message=("These indexes have the same columns, operator classes and predicate. "
                         "Every write pays for both, and only one can ever be chosen by the "
                         "planner."
                         + (f" Roughly {fmt_bytes(wasted)} of write amplification." if wasted else "")),
                recommendation=duplicate_fix,
                columns=MYSQL_DUPLICATE_COLUMNS if ctx.engine == "mysql" else DUPLICATE_COLUMNS,
                rows=duplicates[: max(1, ctx.thresholds.top_n)],
            ))
        metrics["duplicate_count"] = len(duplicates)
        metrics["duplicate_wasted_bytes"] = sum(
            integer(row, "duplicate_bytes") or integer(row, "index_bytes") for row in duplicates
        )

        unused = rows.get("unused", [])
        unused_bytes = sum(integer(row, "index_bytes") for row in unused)
        if unused:
            severity = SEVERITY_WARNING if unused_bytes >= WASTED_WARNING_BYTES else SEVERITY_NOTICE
            stats_age = min(
                (number(row, "stats_age_seconds") for row in unused
                 if row.get("stats_age_seconds") is not None),
                default=None,
            )
            message = (f"{fmt_number(len(unused))} index(es) have never served a read"
                       + (f", holding {fmt_bytes(unused_bytes)} of disk and write cost"
                          if unused_bytes else "")
                       + ".")
            if stats_age is not None:
                message += (f" The counters have been collecting for {fmt_age(stats_age)}, "
                            "so an index is only truly unused if the workload has not changed "
                            "recently (new feature, seasonal report, month-end job).")
            findings.append(Finding(
                severity=severity,
                title=plural(len(unused), "unused index", "unused indexes"),
                message=message,
                recommendation=(
                    "Confirm the index does not serve a rare but critical query "
                    "(month-end report, admin screen), then "
                    + ("DROP INDEX CONCURRENTLY" if ctx.engine == "postgres"
                       else "ALTER TABLE ... DROP INDEX (or make it INVISIBLE first)")
                    + ". Re-check after one full business cycle."
                ),
                columns=MYSQL_UNUSED_COLUMNS if ctx.engine == "mysql" else UNUSED_COLUMNS,
                rows=unused[: max(1, ctx.thresholds.top_n)],
            ))
        metrics["unused_count"] = len(unused)
        metrics["unused_bytes"] = unused_bytes

        prefix = rows.get("prefix", [])
        if prefix:
            findings.append(Finding(
                severity=SEVERITY_NOTICE,
                title=plural(len(prefix), "prefix-redundant index", "prefix-redundant indexes"),
                message=("These non-unique indexes repeat the leading columns of a longer index "
                         "on the same table, so the longer index already answers their lookups."),
                recommendation=("Drop the shorter index unless it is kept deliberately for a "
                                "smaller index footprint or a hot index-only scan."),
                columns=MYSQL_PREFIX_COLUMNS if ctx.engine == "mysql" else PREFIX_COLUMNS,
                rows=prefix[: max(1, ctx.thresholds.top_n)],
            ))
        metrics["prefix_count"] = len(prefix)

        return findings, metrics
