"""Table bloat: dead tuples (PostgreSQL) and reclaimable space (both engines)."""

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
from db_doctor.util import fmt_bytes, fmt_number

DEAD_COLUMNS = (
    ("table_name", "table"),
    ("total_bytes", "size"),
    ("live_rows", "live rows"),
    ("dead_rows", "dead rows"),
    ("dead_pct", "dead %"),
    ("last_autovacuum", "last autovacuum"),
    ("last_vacuum", "last vacuum"),
)

BLOAT_COLUMNS = (
    ("table_name", "table"),
    ("total_bytes", "size"),
    ("reclaimable_bytes", "reclaimable"),
    ("estimated_rows", "rows (est.)"),
    ("heap_pages", "heap pages"),
    ("expected_pages", "expected pages"),
    ("bloat_pct", "bloat %"),
)

MYSQL_COLUMNS = (
    ("table_name", "table"),
    ("total_bytes", "size"),
    ("free_bytes", "free inside"),
    ("estimated_rows", "rows (est.)"),
    ("bloat_pct", "free %"),
    ("update_time", "last update"),
)


class BloatCheck(Check):
    key = "bloat"
    title = "Table bloat"
    purpose = "Dead tuples and reclaimable space per table (estimate, no extension needed)."

    def queries(self, ctx: Context) -> List[QuerySpec]:
        if ctx.engine == "postgres":
            return [QuerySpec("tables", "Dead tuple ratio plus pg_stats based bloat estimate.",
                              render(pg_sql.BLOAT, ctx))]
        return [QuerySpec("tables", "InnoDB DATA_FREE fragmentation estimate.",
                          render(my_sql.BLOAT, ctx))]

    def analyze(self, rows: Dict[str, List[dict]], ctx: Context) -> Tuple[List[Finding], Dict[str, Any]]:
        data = rows.get("tables", [])
        if not data:
            return [], {"tables": 0}

        findings: List[Finding] = []
        thresholds = ctx.thresholds

        # n_dead_tup only carries a value when a vacuum/analyze could not remove
        # the dead rows (usually a long transaction holding back the xmin horizon),
        # so a non-zero number here is a strong signal.
        dead_tables = [
            row for row in data
            if number(row, "dead_pct") >= thresholds.dead_tuple_pct
            and integer(row, "dead_rows") >= thresholds.dead_tuple_min
        ]
        dead_tables.sort(key=lambda row: -number(row, "dead_pct"))
        if dead_tables:
            worst = dead_tables[0]
            severity = SEVERITY_CRITICAL if number(worst, "dead_pct") >= 40 else SEVERITY_WARNING
            findings.append(Finding(
                severity=severity,
                title=f"{fmt_number(len(dead_tables))} table(s) with dead tuples",
                message=(
                    f"Worst is {text(worst, 'table_name')}: "
                    f"{fmt_number(integer(worst, 'dead_rows'))} dead rows "
                    f"({number(worst, 'dead_pct'):.1f}% of {fmt_number(integer(worst, 'live_rows'))} live) "
                    "still inside the table. Rows that survive vacuum passes almost always mean an old "
                    "transaction or a replication slot is holding back the xmin horizon; if the table is "
                    "simply vacuumed too rarely, the count only lags behind."
                ),
                recommendation=(
                    "Find the oldest transaction (transactions check) or idle replication slot and end "
                    "it, then VACUUM (VERBOSE) and watch 'tuples removed'. If the table is simply "
                    "vacuumed too rarely, set autovacuum_vacuum_scale_factor = 0.02 and "
                    "autovacuum_vacuum_threshold = 1000 for it."
                ),
                columns=DEAD_COLUMNS,
                rows=dead_tables[: max(1, thresholds.top_n)],
            ))

        bloated = [
            row for row in data
            if number(row, "bloat_pct") >= thresholds.bloat_pct
            and integer(row, "total_bytes") >= thresholds.min_table_bytes
        ]
        bloated.sort(key=lambda row: -integer(row, "reclaimable_bytes"))
        if bloated:
            worst = bloated[0]
            reclaimable = sum(integer(row, "reclaimable_bytes") for row in bloated)
            if ctx.engine == "mysql":
                severity = SEVERITY_NOTICE
                message = (
                    f"Worst is {text(worst, 'table_name')}: "
                    f"{fmt_bytes(integer(worst, 'free_bytes'))} free inside the tablespace "
                    f"({number(worst, 'bloat_pct'):.1f}%). InnoDB reuses this space for new rows, so "
                    "it is disk footprint rather than query speed."
                )
                recommendation = (
                    "Only rebuild when the disk saving matters: OPTIMIZE TABLE (or ALTER TABLE ... "
                    "ENGINE=InnoDB) needs free space equal to the table and blocks writes unless run "
                    "with online DDL. A plain DELETE does not return space to the filesystem."
                )
                columns = MYSQL_COLUMNS
            else:
                pct = number(worst, "bloat_pct")
                if pct >= 75.0:
                    severity = SEVERITY_CRITICAL
                elif pct >= thresholds.bloat_pct * 2:
                    severity = SEVERITY_WARNING
                else:
                    severity = SEVERITY_NOTICE
                message = (
                    f"Worst is {text(worst, 'table_name')}: {number(worst, 'heap_pages'):,} heap pages "
                    f"against {number(worst, 'expected_pages'):,} expected from average row width "
                    f"({pct:.1f}% above), about {fmt_bytes(integer(worst, 'reclaimable_bytes'))} "
                    "reclaimable inside the table"
                    + (f" ({fmt_bytes(reclaimable)} across all flagged tables)" if len(bloated) > 1 else "")
                    + ". This is an estimate: toast, wide nullable columns or a low fillfactor read "
                    "higher than reality."
                )
                recommendation = (
                    "VACUUM reuses this space for new rows; VACUUM FULL or pg_repack returns it to the "
                    "filesystem (pg_repack does not take an exclusive lock). Re-check with pgstattuple "
                    "before a maintenance window."
                )
                columns = BLOAT_COLUMNS
            findings.append(Finding(
                severity=severity,
                title=f"{fmt_number(len(bloated))} bloated table(s)",
                message=message,
                recommendation=recommendation,
                columns=columns,
                rows=bloated[: max(1, thresholds.top_n)],
            ))

        metrics = {
            "tables_examined": len(data),
            "dead_tuple_tables": len(dead_tables),
            "bloated_tables": len(bloated),
            "max_bloat_pct": round(max((number(row, "bloat_pct") for row in data), default=0.0), 1),
            "max_dead_pct": round(max((number(row, "dead_pct") for row in data), default=0.0), 1),
            "total_dead_rows": sum(integer(row, "dead_rows") for row in data),
            "reclaimable_bytes": sum(integer(row, "reclaimable_bytes") for row in data),
        }
        return findings, metrics
