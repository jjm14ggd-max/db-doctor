"""Sequential scan hotspots: large tables that are read the expensive way."""

from __future__ import annotations

from typing import Any, Dict, List, Tuple

from db_doctor.checks.base import Check, integer, number, text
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
from db_doctor.util import fmt_bytes, fmt_number, plural

COLUMNS = (
    ("table_name", "table"),
    ("seq_scan", "seq scans"),
    ("idx_scan", "index scans"),
    ("seq_scan_pct", "seq %"),
    ("live_rows", "live rows"),
    ("avg_rows_per_scan", "rows/scan"),
    ("total_bytes", "size"),
)

# MySQL counts full-scan row reads, not scan executions, so "rows per scan" is not
# available. What the counters do give is an estimate of how many times the table
# was read end to end.
MYSQL_COLUMNS = (
    ("table_name", "table"),
    ("seq_scan", "full-scan rows"),
    ("idx_scan", "index rows"),
    ("seq_scan_pct", "seq %"),
    ("live_rows", "live rows"),
    ("full_scans_est", "full scans (est.)"),
    ("total_bytes", "size"),
)


class SeqScanCheck(Check):
    key = "seqscan"
    title = "Sequential scan hotspots"
    purpose = "Large tables where sequential scans dominate over index scans."

    def queries(self, ctx: Context) -> List[QuerySpec]:
        if ctx.engine == "postgres":
            return [QuerySpec("tables", "pg_stat_user_tables ordered by rows read by seq scan.",
                              render(pg_sql.SEQSCAN, ctx))]
        return [QuerySpec("tables", "performance_schema full-scan read counts.",
                          render(my_sql.SEQSCAN, ctx))]

    def analyze(self, rows: Dict[str, List[dict]], ctx: Context) -> Tuple[List[Finding], Dict[str, Any]]:
        data = rows.get("tables", [])
        if not data:
            return [], {"tables": 0, "flagged": 0}

        flagged = [
            row for row in data
            if number(row, "seq_scan_pct") >= ctx.thresholds.seqscan_pct
            and integer(row, "live_rows") >= ctx.thresholds.seqscan_min_rows
        ]
        flagged.sort(key=lambda row: -integer(row, "seq_tup_read"))

        metrics: Dict[str, Any] = {
            "tables": len(data),
            "flagged": len(flagged),
            "total_seq_rows_read": sum(integer(row, "seq_tup_read") for row in data),
        }
        if not flagged:
            return [], metrics

        total_read = metrics["total_seq_rows_read"]
        worst = flagged[0]
        severity = SEVERITY_WARNING
        # A full scan of a very large table, repeatedly, is the pattern that
        # actually melts a primary: escalate when rows read run into the billions.
        if total_read >= 10 ** 9 or integer(worst, "seq_tup_read") >= 5 * 10 ** 8:
            severity = SEVERITY_CRITICAL
        elif len(flagged) >= 2 and total_read >= 10 ** 7:
            severity = SEVERITY_NOTICE if ctx.engine == "mysql" else SEVERITY_WARNING

        message = (
            f"{fmt_number(len(flagged))} table(s) are read mostly by full scan; "
            f"{fmt_number(total_read)} rows read that way in total. "
            f"Worst is {text(worst, 'table_name')} "
            f"({number(worst, 'seq_scan_pct'):.1f}% of reads, "
            f"{fmt_number(integer(worst, 'live_rows'))} live rows"
            + (f", {fmt_bytes(integer(worst, 'total_bytes'))}" if integer(worst, "total_bytes") else "")
            + ")."
        )
        if ctx.engine == "mysql":
            message += (" MySQL counts full-scan row reads here, not scan executions, so the "
                        "absolute numbers are not comparable with a PostgreSQL report; "
                        "'full scans (est.)' is those row reads divided by the table's row count.")
        recommendation = (
            "For each table decide which it is: a missing index for a selective predicate "
            "(add one and verify with EXPLAIN), or a genuinely bulk query where a seq scan is "
            "correct (leave it, but make sure it does not run on the primary in peak hours). "
            + ("A high 'full scans (est.)' on a big table means the same rows are read end to end "
               "over and over: find the query (performance_schema digest) and give it an index "
               "or a WHERE clause."
               if ctx.engine == "mysql" else
               "A small 'rows/scan' means many short scans: check for OR conditions or a cast that "
               "disables the index. A rows/scan close to the table size means the query reads "
               "everything: add a WHERE clause or an index-only path.")
        )

        finding = Finding(
            severity=severity,
            title=plural(len(flagged), "sequential-scan hotspot"),
            message=message,
            recommendation=recommendation,
            columns=MYSQL_COLUMNS if ctx.engine == "mysql" else COLUMNS,
            rows=flagged[: max(1, ctx.thresholds.top_n)],
        )
        return [finding], metrics
