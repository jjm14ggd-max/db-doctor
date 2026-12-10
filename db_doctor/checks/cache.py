"""Buffer cache efficiency, temp-file spills and connection saturation."""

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

TABLE_COLUMNS = (
    ("table_name", "table"),
    ("heap_blks_read", "blocks read"),
    ("heap_hit_pct", "heap hit %"),
    ("heap_read_bytes", "read (bytes)"),
)


class CacheCheck(Check):
    key = "cache"
    title = "Buffer cache & connections"
    purpose = "Cache hit ratio, temp-file spills and how close the instance is to max_connections."

    def queries(self, ctx: Context) -> List[QuerySpec]:
        if ctx.engine == "postgres":
            return [
                QuerySpec("database", "Cache hit ratio and temp/deadlock counters for this database.",
                          render(pg_sql.CACHE_DATABASE, ctx)),
                QuerySpec("tables", "Per-table heap read ratio (where the misses come from).",
                          render(pg_sql.CACHE_TABLES, ctx)),
                QuerySpec("settings", "Memory and connection settings for context.",
                          render(pg_sql.CACHE_SETTINGS, ctx)),
                QuerySpec("connections", "Session counts against max_connections.",
                          render(pg_sql.CACHE_CONNECTIONS, ctx)),
            ]
        return [
            QuerySpec("status", "InnoDB buffer pool and temp table counters.",
                      render(my_sql.CACHE_STATUS, ctx)),
            QuerySpec("variables", "Buffer pool size and connection limit.",
                      render(my_sql.CACHE_VARIABLES, ctx)),
            QuerySpec("tables", "Tables ranked by read operations.",
                      render(my_sql.CACHE_TABLES, ctx)),
        ]

    def analyze(self, rows: Dict[str, List[dict]], ctx: Context) -> Tuple[List[Finding], Dict[str, Any]]:
        if ctx.engine == "postgres":
            return self._analyze_postgres(rows, ctx)
        return self._analyze_mysql(rows, ctx)

    # ---------------------------------------------------------------- postgres
    def _analyze_postgres(self, rows, ctx) -> Tuple[List[Finding], Dict[str, Any]]:
        database = (rows.get("database") or [{}])[0]
        connections = (rows.get("connections") or [{}])[0]
        settings = {row.get("name"): row for row in rows.get("settings", [])}

        findings: List[Finding] = []
        accesses = integer(database, "block_accesses")
        hit_pct = database.get("cache_hit_pct")
        hit = None if hit_pct is None else number(database, "cache_hit_pct")
        metrics: Dict[str, Any] = {
            "cache_hit_pct": hit,
            "block_accesses": accesses,
            "shared_buffers_bytes": integer(database, "shared_buffers_bytes"),
            "database_bytes": integer(database, "database_bytes"),
            "temp_files": integer(database, "temp_files"),
            "temp_bytes": integer(database, "temp_bytes"),
            "deadlocks": integer(database, "deadlocks"),
        }
        if integer(database, "shared_buffers_bytes") and integer(database, "database_bytes"):
            metrics["shared_buffers_pct_of_db"] = round(
                100.0 * integer(database, "shared_buffers_bytes") / integer(database, "database_bytes"), 1
            )

        if hit is not None and accesses >= 1000:
            if hit < 90:
                findings.append(Finding(
                    severity=SEVERITY_CRITICAL,
                    title=f"Buffer cache hit ratio {hit:.2f}%",
                    message=(f"Only {hit:.2f}% of {fmt_number(accesses)} block accesses were served "
                             f"from shared_buffers; {fmt_number(integer(database, 'blks_read'))} reads "
                             "went to the OS or disk. Queries are paying for physical I/O."),
                    recommendation=("Size shared_buffers to roughly 25% of RAM, then check whether the "
                                    "hot working set still exceeds it: the per-table table below shows "
                                    "where the misses are. Add or fix indexes for the queries that scan "
                                    "these tables."),
                ))
            elif hit < ctx.thresholds.cache_hit_pct:
                findings.append(Finding(
                    severity=SEVERITY_WARNING,
                    title=f"Buffer cache hit ratio {hit:.2f}%",
                    message=(f"{hit:.2f}% of {fmt_number(accesses)} block accesses hit shared_buffers, "
                             f"below the {ctx.thresholds.cache_hit_pct:.2f}% guideline."),
                    recommendation=("Confirm the misses are on indexes/heap of an active table (table "
                                    "list below). If shared_buffers is far below effective_cache_size, "
                                    "raise it in steps and watch the hit ratio over a full day."),
                ))

        tables = rows.get("tables", [])
        cold = [
            row for row in tables
            if row.get("heap_hit_pct") is not None
            and number(row, "heap_hit_pct") < ctx.thresholds.table_cache_hit_pct
            and integer(row, "heap_blks_read") >= 1000
        ]
        if cold:
            findings.append(Finding(
                severity=SEVERITY_NOTICE,
                title=f"{plural(len(cold), 'table')} read mostly from disk",
                message=("These tables miss the cache on most heap reads: for them every scan "
                         "costs physical I/O, so a missing index hurts twice."),
                recommendation=("Check the access path for these tables (seqscan check), and consider "
                                "partitioning or archiving the cold part of the table."),
                columns=TABLE_COLUMNS,
                rows=cold[: max(1, ctx.thresholds.top_n)],
            ))
        metrics["cold_tables"] = len(cold)

        temp_bytes = integer(database, "temp_bytes")
        if temp_bytes >= 1024 ** 3:
            findings.append(Finding(
                severity=SEVERITY_NOTICE,
                title=f"Temp file writes {fmt_bytes(temp_bytes)}",
                message=(f"{fmt_number(integer(database, 'temp_files'))} temp files totalling "
                         f"{fmt_bytes(temp_bytes)}: sorts and hashes are spilling to disk."),
                recommendation=("Raise work_mem for the reporting role (SET LOCAL work_mem), or fix "
                                "the query: large sorts usually mean a missing index or an "
                                "unnecessary DISTINCT/ORDER BY."),
            ))

        connection_pct = connections.get("connection_pct")
        if connection_pct is not None:
            pct = number(connections, "connection_pct")
            metrics["connection_pct"] = pct
            metrics["sessions"] = integer(connections, "total_sessions")
            metrics["max_connections"] = integer(connections, "max_connections")
            if pct >= 95:
                findings.append(Finding(
                    severity=SEVERITY_CRITICAL,
                    title=f"Connections at {pct:.0f}% of max_connections",
                    message=(f"{fmt_number(integer(connections, 'client_sessions'))} client sessions "
                             "against max_connections="
                             f"{fmt_number(integer(connections, 'max_connections'))}. "
                             "New connections will be refused soon."),
                    recommendation=("Put PgBouncer (transaction pooling) in front of the application, or "
                                    "raise max_connections together with memory. Check for leaked "
                                    "connections: idle sessions that never close."),
                ))
            elif pct >= ctx.thresholds.connection_pct:
                findings.append(Finding(
                    severity=SEVERITY_WARNING,
                    title=f"Connections at {pct:.0f}% of max_connections",
                    message=(f"{fmt_number(integer(connections, 'client_sessions'))} client sessions "
                             f"({fmt_number(integer(connections, 'active_sessions'))} active, "
                             f"{fmt_number(integer(connections, 'idle_sessions'))} idle) against "
                             f"max_connections={fmt_number(integer(connections, 'max_connections'))}."),
                    recommendation=("Use a connection pool (PgBouncer) and set a per-role "
                                    "connection limit (ALTER ROLE ... CONNECTION LIMIT) for batch jobs."),
                ))

        if settings:
            metrics["shared_buffers"] = settings.get("shared_buffers", {}).get("setting")
            metrics["effective_cache_size"] = settings.get("effective_cache_size", {}).get("setting")
            metrics["work_mem"] = settings.get("work_mem", {}).get("setting")

        return findings, metrics

    # ------------------------------------------------------------------- mysql
    def _analyze_mysql(self, rows, ctx) -> Tuple[List[Finding], Dict[str, Any]]:
        status = {text(row, "name"): number(row, "value") for row in rows.get("status", [])}
        variables = {text(row, "name"): text(row, "value") for row in rows.get("variables", [])}

        read_requests = status.get("Innodb_buffer_pool_read_requests", 0.0)
        physical_reads = status.get("Innodb_buffer_pool_reads", 0.0)
        hit = None
        if read_requests > 0:
            hit = round(100.0 * (1.0 - physical_reads / read_requests), 2)

        findings: List[Finding] = []
        metrics: Dict[str, Any] = {
            "cache_hit_pct": hit,
            "read_requests": int(read_requests),
            "physical_reads": int(physical_reads),
            "buffer_pool_bytes": int(float(variables.get("innodb_buffer_pool_size") or 0)),
            "temp_disk_tables": int(status.get("Created_tmp_disk_tables", 0.0)),
            "temp_tables": int(status.get("Created_tmp_tables", 0.0)),
            "deadlocks": int(status.get("Innodb_deadlocks", 0.0)),
        }

        if hit is not None and read_requests >= 1000:
            if hit < 90:
                findings.append(Finding(
                    severity=SEVERITY_CRITICAL,
                    title=f"InnoDB buffer pool hit ratio {hit:.2f}%",
                    message=(f"{fmt_number(int(physical_reads))} of {fmt_number(int(read_requests))} "
                             "buffer pool read requests went to disk."),
                    recommendation=("Increase innodb_buffer_pool_size (change needs a restart or an "
                                    "online resize) so the hot data set fits in memory."),
                ))
            elif hit < ctx.thresholds.cache_hit_pct:
                findings.append(Finding(
                    severity=SEVERITY_WARNING,
                    title=f"InnoDB buffer pool hit ratio {hit:.2f}%",
                    message=f"Below the {ctx.thresholds.cache_hit_pct:.2f}% guideline.",
                    recommendation=("Check the buffer pool size against the data set size; growth in "
                                    "the data set usually shows up here first."),
                ))

        temp_tables = metrics["temp_tables"]
        disk_tables = metrics["temp_disk_tables"]
        if temp_tables >= 1000 and disk_tables / max(temp_tables, 1) >= 0.25:
            findings.append(Finding(
                severity=SEVERITY_NOTICE,
                title=f"{fmt_number(disk_tables)} temp tables spilled to disk",
                message=(f"{100.0 * disk_tables / temp_tables:.0f}% of {fmt_number(temp_tables)} internal "
                         "temp tables went to disk (tmp_table_size / max_heap_table_size too small, or "
                         "large GROUP BY / DISTINCT)."),
                recommendation=("Raise tmp_table_size and max_heap_table_size (session level for reports) "
                                "or fix the query's grouping and sorting."),
            ))

        max_connections = integer(variables, "max_connections") or 0
        connected = int(status.get("Threads_connected", 0.0))
        if max_connections:
            pct = round(100.0 * connected / max_connections, 1)
            metrics["connection_pct"] = pct
            metrics["sessions"] = connected
            metrics["max_connections"] = max_connections
            if pct >= 95:
                findings.append(Finding(
                    severity=SEVERITY_CRITICAL,
                    title=f"Connections at {pct:.0f}% of max_connections",
                    message=f"{connected} of {max_connections} connections in use.",
                    recommendation=("Add a connection pool (ProxySQL, application pool) before new "
                                    "connections start failing with 'Too many connections'."),
                ))
            elif pct >= ctx.thresholds.connection_pct:
                findings.append(Finding(
                    severity=SEVERITY_WARNING,
                    title=f"Connections at {pct:.0f}% of max_connections",
                    message=f"{connected} of {max_connections} connections in use.",
                    recommendation="Pool connections and cap batch jobs with a dedicated user.",
                ))

        tables = rows.get("tables", [])
        if tables:
            metrics["top_read_tables"] = [
                {"table": f"{text(r, 'schema_name')}.{text(r, 'table_name')}",
                 "read_ops": integer(r, "read_ops")}
                for r in tables[:5]
            ]

        return findings, metrics
