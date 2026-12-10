"""Check logic: severity rules, ordering, and engine-specific behaviour."""


from db_doctor import checks as registry
from db_doctor.checks.locks import lock_paths
from db_doctor.models import (
    SEVERITY_CRITICAL,
    SEVERITY_NOTICE,
    SEVERITY_WARNING,
)


def _findings(result):
    return {finding.title: finding for finding in result.findings}


# ------------------------------------------------------------------------ locks
BLOCKED = {
    "blocked_pid": 30,
    "blocker_pid": 20,
    "wait_seconds": 12.0,
    "blocked_user": "app",
    "blocked_state": "active",
    "blocked_query": "UPDATE orders SET status='x' WHERE id=1",
    "blocker_user": "etl",
    "blocker_state": "idle in transaction",
    "blocker_xact_seconds": 400,
    "lock_mode": "ShareLock",
    "relation": "orders",
}


def test_locks_clean_instance_has_no_findings(ctx):
    findings, metrics = registry.BY_KEY["locks"].analyze({"locks": []}, ctx)
    assert findings == []
    assert metrics["blocked_sessions"] == 0


def test_locks_short_wait_is_a_notice(ctx):
    findings, _ = registry.BY_KEY["locks"].analyze({"locks": [dict(BLOCKED, wait_seconds=1.5)]}, ctx)
    assert findings[0].severity == SEVERITY_NOTICE


def test_locks_wait_above_threshold_is_a_warning(ctx):
    findings, _ = registry.BY_KEY["locks"].analyze({"locks": [dict(BLOCKED, wait_seconds=8.0)]}, ctx)
    assert findings[0].severity == SEVERITY_WARNING
    assert "8.0s" in findings[0].message


def test_locks_very_long_wait_is_critical(ctx):
    findings, _ = registry.BY_KEY["locks"].analyze({"locks": [dict(BLOCKED, wait_seconds=45.0)]}, ctx)
    assert findings[0].severity == SEVERITY_CRITICAL


def test_lock_chain_is_root_first_and_depth_ordered(ctx):
    rows = [
        dict(BLOCKED, blocked_pid=30, blocker_pid=20, wait_seconds=30.0),
        dict(BLOCKED, blocked_pid=20, blocker_pid=10, wait_seconds=5.0),
        dict(BLOCKED, blocked_pid=40, blocker_pid=10, wait_seconds=1.0),
    ]
    findings, metrics = registry.BY_KEY["locks"].analyze({"locks": rows}, ctx)
    table = findings[0].rows
    assert [r["blocked_pid"] for r in table] == [20, 40, 30]
    assert table[0]["chain"] == "10 -> 20"
    assert table[2]["chain"] == "10 -> 20 -> 30"
    assert metrics["lock_chains"] == 1
    assert metrics["blocked_sessions"] == 3


def test_lock_paths_handles_cycles():
    rows = [{"blocked_pid": 1, "blocker_pid": 2}, {"blocked_pid": 2, "blocker_pid": 1}]
    paths = lock_paths(rows)
    assert 1 in paths and 2 in paths  # must not recurse forever


def test_lock_paths_ignores_incomplete_rows():
    assert lock_paths([{"blocked_pid": 5}]) == {}


# ----------------------------------------------------------------- transactions
def _xact(**overrides):
    row = {
        "pid": 42,
        "user": "app",
        "app": "web",
        "client": "10.0.0.9",
        "database": "demo",
        "state": "idle in transaction",
        "wait": "",
        "xact_seconds": 600.0,
        "state_seconds": 600.0,
        "query_seconds": 600.0,
        "query": "UPDATE orders SET status='x' WHERE id=1",
        "issue": "idle in transaction",
    }
    row.update(overrides)
    return row


def test_idle_in_transaction_under_an_hour_is_warning(ctx):
    findings, _ = registry.BY_KEY["transactions"].analyze({"transactions": [_xact()]}, ctx)
    assert findings[0].severity == SEVERITY_WARNING
    assert "idle in transaction" in findings[0].title


def test_idle_in_transaction_over_an_hour_is_critical(ctx):
    findings, _ = registry.BY_KEY["transactions"].analyze({"transactions": [_xact(xact_seconds=4000.0)]}, ctx)
    assert findings[0].severity == SEVERITY_CRITICAL


def test_long_query_escalates_with_age(ctx):
    base = dict(issue="long running query", state="active", xact_seconds=70.0,
                state_seconds=70.0, query_seconds=70.0)
    findings, _ = registry.BY_KEY["transactions"].analyze({"transactions": [_xact(**base)]}, ctx)
    assert findings[0].severity == SEVERITY_WARNING

    findings, _ = registry.BY_KEY["transactions"].analyze(
        {"transactions": [_xact(**dict(base, xact_seconds=900.0, query_seconds=900.0,
                                    state_seconds=900.0))]}, ctx
    )
    assert findings[0].severity == SEVERITY_CRITICAL


def test_transactions_are_grouped_by_issue(ctx):
    rows = [
        _xact(pid=1),
        _xact(pid=2),
        _xact(pid=3, issue="long running query", state="active"),
    ]
    findings, metrics = registry.BY_KEY["transactions"].analyze({"transactions": rows}, ctx)
    assert len(findings) == 2
    assert metrics["by_issue"]["idle in transaction"] == 2


# ---------------------------------------------------------------------- indexes
def _unused(**overrides):
    row = {
        "schema_name": "public",
        "table_name": "orders",
        "index_name": "idx_orders_status",
        "index_scans": 0,
        "index_bytes": 1024 * 1024,
        "index_size": "1 MB",
        "definition": "CREATE INDEX idx_orders_status ON orders (status)",
        "stats_age_seconds": 86400 * 30,
    }
    row.update(overrides)
    return row


def test_small_unused_index_is_a_notice(ctx):
    findings, _ = registry.BY_KEY["indexes"].analyze({"unused": [_unused()]}, ctx)
    unused = [f for f in findings if "unused" in f.title][0]
    assert unused.severity == SEVERITY_NOTICE
    assert "30 days" in unused.message


def test_large_unused_index_set_is_a_warning(ctx):
    rows = [_unused(index_bytes=800 * 1024 ** 2), _unused(index_name="idx2", index_bytes=400 * 1024 ** 2)]
    findings, metrics = registry.BY_KEY["indexes"].analyze({"unused": rows}, ctx)
    unused = [f for f in findings if "unused" in f.title][0]
    assert unused.severity == SEVERITY_WARNING
    assert metrics["unused_bytes"] > 1024 ** 3


def test_duplicate_indexes_are_warned(ctx):
    rows = [{
        "table_name": "orders", "index_name": "a", "duplicate_of": "b",
        "index_bytes": 2048, "duplicate_bytes": 2048, "definition": "CREATE INDEX a ...",
    }]
    findings, metrics = registry.BY_KEY["indexes"].analyze({"duplicate": rows}, ctx)
    assert findings[0].severity == SEVERITY_WARNING
    assert metrics["duplicate_wasted_bytes"] == 2048


def test_invalid_index_is_critical(ctx):
    rows = [{"table_name": "orders", "index_name": "broken", "index_bytes": 10 * 1024 ** 2,
             "definition": "CREATE INDEX broken ..."}]
    findings, _ = registry.BY_KEY["indexes"].analyze({"invalid": rows}, ctx)
    assert findings[0].severity == SEVERITY_CRITICAL
    assert "invalid" in findings[0].title


def test_prefix_redundancy_is_a_notice(ctx):
    rows = [{"table_name": "orders", "index_name": "a", "superset_index": "b",
             "prefix_columns": 1, "superset_columns": 2, "definition": "CREATE INDEX a ..."}]
    findings, _ = registry.BY_KEY["indexes"].analyze({"prefix": rows}, ctx)
    assert findings[0].severity == SEVERITY_NOTICE


def test_indexes_clean(ctx):
    findings, metrics = registry.BY_KEY["indexes"].analyze(
        {"unused": [], "duplicate": [], "prefix": [], "invalid": []}, ctx
    )
    assert findings == []
    assert metrics["unused_count"] == 0


# ------------------------------------------------------------------------ bloat
def _bloat(**overrides):
    row = {
        "schema_name": "public",
        "table_name": "orders",
        "heap_size": "5 GB",
        "total_size": "6 GB",
        "total_bytes": 6 * 1024 ** 3,
        "estimated_rows": 1000000,
        "live_rows": 800000,
        "dead_rows": 200000,
        "dead_pct": 20.0,
        "heap_pages": 700000,
        "expected_pages": 400000,
        "bloat_pct": 42.9,
        "reclaimable_bytes": 2 * 1024 ** 3,
        "avg_row_width": 120,
        "last_vacuum": "2026-12-01 00:00:00+09",
        "last_autovacuum": None,
    }
    row.update(overrides)
    return row


def test_dead_tuples_are_reported(ctx):
    findings, metrics = registry.BY_KEY["bloat"].analyze({"tables": [_bloat()]}, ctx)
    dead = [f for f in findings if "dead tuples" in f.title][0]
    assert dead.severity == SEVERITY_WARNING
    assert metrics["total_dead_rows"] == 200000


def test_more_than_40_percent_dead_is_critical(ctx):
    findings, _ = registry.BY_KEY["bloat"].analyze({"tables": [_bloat(dead_pct=60.0, dead_rows=600000)]}, ctx)
    dead = [f for f in findings if "dead tuples" in f.title][0]
    assert dead.severity == SEVERITY_CRITICAL


def test_bloat_only_is_a_notice(ctx):
    findings, _ = registry.BY_KEY["bloat"].analyze(
        {"tables": [_bloat(dead_rows=0, dead_pct=0.0, bloat_pct=25.0)]}, ctx
    )
    assert [f.severity for f in findings] == [SEVERITY_NOTICE]
    assert "estimate" in findings[0].message


def test_extreme_bloat_is_critical(ctx):
    findings, _ = registry.BY_KEY["bloat"].analyze(
        {"tables": [_bloat(bloat_pct=82.0, dead_rows=0, dead_pct=0.0)]}, ctx
    )
    assert findings[0].severity == SEVERITY_CRITICAL
    assert "reclaimable" in findings[0].message


def test_bloat_metrics_sum_reclaimable_space(ctx):
    rows = [_bloat(), _bloat(table_name="events", reclaimable_bytes=1024 ** 3)]
    _, metrics = registry.BY_KEY["bloat"].analyze({"tables": rows}, ctx)
    assert metrics["reclaimable_bytes"] == 3 * 1024 ** 3


def test_mysql_fragmentation_is_a_notice(mysql_ctx):
    row = {"table_name": "orders", "total_size": "3 GB", "total_bytes": 3 * 1024 ** 3,
           "estimated_rows": 10, "free_bytes": 1024 ** 3, "bloat_pct": 33.0}
    findings, _ = registry.BY_KEY["bloat"].analyze({"tables": [row]}, mysql_ctx)
    assert findings[0].severity == SEVERITY_NOTICE
    assert "InnoDB" in findings[0].message


def test_bloat_ignores_small_tables(ctx):
    findings, _ = registry.BY_KEY["bloat"].analyze(
        {"tables": [_bloat(total_bytes=4096, bloat_pct=90.0)]}, ctx
    )
    assert [f.title for f in findings] == ["1 table(s) with dead tuples"]


# ------------------------------------------------------------------------ cache
def _cache_rows(**overrides):
    database = {
        "database": "demo",
        "blks_hit": 85000,
        "blks_read": 15000,
        "block_accesses": 100000,
        "cache_hit_pct": 85.0,
        "temp_files": 3,
        "temp_bytes": 1024 * 1024,
        "temp_bytes_pretty": "1 MB",
        "deadlocks": 0,
        "stats_reset": None,
        "database_bytes": 1024 ** 3,
        "database_size": "1 GB",
        "shared_buffers_bytes": 256 * 1024 ** 2,
    }
    database.update(overrides)
    connections = {
        "total_sessions": 40, "active_sessions": 5, "idle_sessions": 30,
        "idle_in_xact_sessions": 1, "client_sessions": 40,
        "max_connections": 100, "connection_pct": 40.0,
    }
    return {"database": [database], "tables": [], "settings": [], "connections": [connections]}


def test_low_cache_hit_ratio_is_critical(ctx):
    findings, metrics = registry.BY_KEY["cache"].analyze(_cache_rows(), ctx)
    assert findings[0].severity == SEVERITY_CRITICAL
    assert metrics["cache_hit_pct"] == 85.0


def test_cache_hit_just_below_threshold_is_a_warning(ctx):
    findings, _ = registry.BY_KEY["cache"].analyze(_cache_rows(cache_hit_pct=97.5), ctx)
    assert findings[0].severity == SEVERITY_WARNING


def test_healthy_cache_has_no_findings(ctx):
    findings, _ = registry.BY_KEY["cache"].analyze(_cache_rows(cache_hit_pct=99.6, blks_read=400), ctx)
    assert findings == []


def test_connection_saturation_warns_and_then_blocks(ctx):
    rows = _cache_rows(cache_hit_pct=99.9)
    rows["connections"][0].update(connection_pct=85.0, client_sessions=85)
    findings, _ = registry.BY_KEY["cache"].analyze(rows, ctx)
    assert findings[0].severity == SEVERITY_WARNING

    rows = _cache_rows(cache_hit_pct=99.9)
    rows["connections"][0].update(connection_pct=97.0, client_sessions=97)
    findings, _ = registry.BY_KEY["cache"].analyze(rows, ctx)
    assert findings[0].severity == SEVERITY_CRITICAL


def test_temp_spill_is_reported(ctx):
    findings, _ = registry.BY_KEY["cache"].analyze(
        _cache_rows(cache_hit_pct=99.9, temp_bytes=3 * 1024 ** 3), ctx
    )
    assert any("Temp file" in finding.title for finding in findings)


def test_mysql_cache_metrics(mysql_ctx):
    rows = {
        "status": [
            {"name": "Innodb_buffer_pool_read_requests", "value": "1000000"},
            {"name": "Innodb_buffer_pool_reads", "value": "10000"},
            {"name": "Threads_connected", "value": "20"},
            {"name": "Created_tmp_tables", "value": "500"},
            {"name": "Created_tmp_disk_tables", "value": "10"},
            {"name": "Innodb_deadlocks", "value": "0"},
        ],
        "variables": [
            {"name": "max_connections", "value": "151"},
            {"name": "innodb_buffer_pool_size", "value": "268435456"},
        ],
        "tables": [],
    }
    findings, metrics = registry.BY_KEY["cache"].analyze(rows, mysql_ctx)
    assert metrics["cache_hit_pct"] == 99.0
    assert metrics["buffer_pool_bytes"] == 268435456
    assert metrics["connection_pct"] == 13.2
    assert findings == []


# ---------------------------------------------------------------------- seqscan
def _seq(**overrides):
    row = {
        "schema_name": "public",
        "table_name": "orders",
        "seq_scan": 500,
        "seq_tup_read": 50_000_000,
        "idx_scan": 20,
        "live_rows": 400_000,
        "seq_scan_pct": 96.2,
        "avg_rows_per_scan": 100_000,
        "total_bytes": 4 * 1024 ** 3,
        "total_size": "4 GB",
    }
    row.update(overrides)
    return row


def test_seq_scan_hotspot_is_flagged(ctx):
    findings, metrics = registry.BY_KEY["seqscan"].analyze({"tables": [_seq()]}, ctx)
    assert findings[0].severity == SEVERITY_WARNING
    assert metrics["flagged"] == 1
    assert "orders" in findings[0].message


def test_seq_scan_on_index_heavy_table_is_ignored(ctx):
    findings, _ = registry.BY_KEY["seqscan"].analyze({"tables": [_seq(seq_scan_pct=20.0)]}, ctx)
    assert findings == []


def test_seq_scan_billions_of_rows_is_critical(ctx):
    findings, _ = registry.BY_KEY["seqscan"].analyze(
        {"tables": [_seq(seq_tup_read=2 * 10 ** 9)]}, ctx
    )
    assert findings[0].severity == SEVERITY_CRITICAL


def test_mysql_seq_scan_message_notes_the_difference(mysql_ctx):
    findings, _ = registry.BY_KEY["seqscan"].analyze({"tables": [_seq()]}, mysql_ctx)
    assert "MySQL counts" in findings[0].message


# ------------------------------------------------------------------- run(): errors
def test_check_run_isolates_a_failing_query(ctx, fake_factory):
    conn = fake_factory(
        responses=[("pg_stat_activity", [_xact()])],
        fail_on=["pg_locks"],
    )
    result = registry.BY_KEY["locks"].run(conn, ctx)
    assert result.error and "permission denied" in result.error
    assert result.status == "error"

    result = registry.BY_KEY["transactions"].run(conn, ctx)
    assert result.error is None
    assert result.findings


def test_check_run_records_query_count(ctx, fake_factory):
    conn = fake_factory(responses=[("pg_stat_user_indexes", [_unused()])])
    result = registry.BY_KEY["indexes"].run(conn, ctx)
    assert result.row_counts["unused"] == 1
    assert result.duration_ms >= 0
