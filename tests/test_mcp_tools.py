"""The four tools, driven against a scripted connection (no database needed)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from db_doctor.errors import ConfigError, GuardrailError
from db_doctor.mcp import plan as plan_module
from db_doctor.mcp.protocol import ToolContext
from db_doctor.mcp.tools import TOOLS
from tests.fakes import ScriptedConnection, make_runtime

DATA = Path(__file__).resolve().parent / "data"

LOCK_ROWS = [
    {
        "blocked_pid": 102, "blocked_user": "checkout", "blocked_app": "orders-api",
        "blocked_client": "10.0.0.9", "blocked_state": "active",
        "blocked_wait": "Lock:transactionid", "wait_seconds": 42.3,
        "blocked_query": "UPDATE orders SET status = 'paid' WHERE id = 900001",
        "blocker_pid": 101, "blocker_user": "batch", "blocker_app": "etl",
        "blocker_client": "10.0.0.7", "blocker_state": "idle in transaction",
        "blocker_xact_seconds": 300.0,
        "blocker_query": "UPDATE orders SET status = 'held' /* owner@example.com */",
        "lock_type": "transactionid", "lock_mode": "ShareLock", "relation": "xid 8123",
    },
    {
        "blocked_pid": 103, "blocked_user": "checkout", "blocked_app": "orders-api",
        "blocked_client": "10.0.0.10", "blocked_state": "active",
        "blocked_wait": "Lock:transactionid", "wait_seconds": 30.0,
        "blocked_query": "UPDATE orders SET status = 'paid' WHERE id = 900001",
        "blocker_pid": 102, "blocker_user": "checkout", "blocker_app": "orders-api",
        "blocker_client": "10.0.0.9", "blocker_state": "active",
        "blocker_xact_seconds": 42.0,
        "blocker_query": "UPDATE orders SET status = 'paid' WHERE id = 900001",
        "lock_type": "transactionid", "lock_mode": "ShareLock", "relation": "xid 8124",
    },
]

IDLE_ROWS = [
    {"pid": 101, "user": "batch", "app": "etl", "client": "10.0.0.7",
     "state": "idle in transaction", "idle_seconds": 280.0, "xact_seconds": 300.0,
     "query": "UPDATE orders SET status = 'held'"},
]

STATE_ROWS = [{"state": "active", "sessions": 2}, {"state": "idle", "sessions": 5}]

LOCK_RESPONSES = [
    ("-- Blocking sessions", LOCK_ROWS),
    ("idle in transaction (aborted)", IDLE_ROWS),
    ("GROUP BY 1", STATE_ROWS),
]


def test_diagnose_health_returns_a_report_and_closes_the_session() -> None:
    runtime, made = make_runtime(LOCK_RESPONSES)
    result = TOOLS["diagnose_health"](ToolContext(runtime=runtime), {"checks": ["locks"], "top": 3})
    assert result.structured["engine"] == "postgres"
    assert result.structured["server_version"] == "16.2"
    assert result.structured["read_only"] is True
    assert result.structured["counts"]["critical"] == 1
    assert result.structured["target"] == "postgresql://app@db.internal:5432/demo"
    assert "db-doctor report" in result.text
    assert made and made[0].closed


def test_diagnose_health_masks_a_personal_address_in_query_text() -> None:
    rows = [dict(LOCK_ROWS[0],
                 blocked_query="SELECT * FROM users WHERE email = 'owner@example.com'")]
    runtime, _ = make_runtime([("-- Blocking sessions", rows), ("GROUP BY 1", STATE_ROWS),
                               ("idle in transaction (aborted)", [])])
    result = TOOLS["diagnose_health"](ToolContext(runtime=runtime), {"checks": ["locks"]})
    assert "owner@example.com" not in json.dumps(result.structured, ensure_ascii=False)
    assert "owner@example.com" not in result.text
    assert "***" in result.text


def test_diagnose_health_rejects_an_unknown_check() -> None:
    runtime, _ = make_runtime()
    with pytest.raises(ConfigError):
        TOOLS["diagnose_health"](ToolContext(runtime=runtime), {"checks": ["nonexistent"]})


def test_explain_slow_query_reads_a_real_plan() -> None:
    plan_json = json.loads((DATA / "pg_plan_seqscan.json").read_text())
    responses = [
        ("EXPLAIN (ANALYZE false", [{"QUERY PLAN": plan_json}]),
        ("FROM pg_class", [{"relation": "orders", "schema": "public", "visible": True,
                            "estimated_rows": 20000, "total_bytes": 9592832,
                            "seq_scan": 3, "idx_scan": 10, "live_rows": 20000}]),
        ("FROM pg_indexes", [{"schemaname": "public", "tablename": "orders",
                              "indexname": "orders_pkey",
                              "indexdef": "CREATE UNIQUE INDEX orders_pkey ON public.orders (id)"}]),
    ]
    runtime, made = make_runtime(responses)
    result = TOOLS["explain_slow_query"](ToolContext(runtime=runtime), {
        "sql": "SELECT count(*) FROM public.orders WHERE payload LIKE '%needle%'"})
    data = result.structured
    assert data["engine"] == "postgres"
    assert data["analyzed"] is False
    assert data["summary"]["seq_scans"] >= 1
    codes = {finding["code"] for finding in data["findings"]}
    assert "sequential_scan" in codes
    assert data["relations"][0]["relation"] == "orders"
    assert data["existing_indexes"][0]["indexname"] == "orders_pkey"
    assert "Diagnosis points" in result.text
    assert made[0].closed
    assert any("EXPLAIN" in sql for sql in made[0].executed)


def test_explain_slow_query_can_omit_the_raw_plan() -> None:
    plan_json = json.loads((DATA / "pg_plan_bitmap.json").read_text())
    runtime, _ = make_runtime([
        ("EXPLAIN (ANALYZE false", [{"QUERY PLAN": plan_json}]),
        ("FROM pg_class", []), ("FROM pg_indexes", []),
    ])
    result = TOOLS["explain_slow_query"](ToolContext(runtime=runtime), {
        "sql": "SELECT * FROM orders WHERE customer_id = 42", "include_plan": False})
    assert "plan" not in result.structured
    assert "Execution plan" in result.text


@pytest.mark.parametrize("sql", [
    "DELETE FROM orders",
    "SELECT 1; SELECT 2",
    "SELECT pg_sleep(60)",
    "SELECT * FROM orders FOR UPDATE",
])
def test_only_guarded_sql_reaches_a_connection(sql: str) -> None:
    runtime, made = make_runtime()
    with pytest.raises(GuardrailError):
        TOOLS["explain_slow_query"](ToolContext(runtime=runtime), {"sql": sql})
    assert made == []  # refused before connecting


def test_plan_markdown_lists_indexes_and_next_steps() -> None:
    plan_json = json.loads((DATA / "pg_plan_seqscan.json").read_text())
    result = plan_module.explain(
        ScriptedConnection([
            ("EXPLAIN (ANALYZE false", [{"QUERY PLAN": plan_json}]),
            ("FROM pg_class", [{"relation": "orders", "schema": "public", "visible": True,
                                "estimated_rows": 20000, "total_bytes": 9592832,
                                "seq_scan": 1, "idx_scan": 1, "live_rows": 20000}]),
            ("FROM pg_indexes", []),
        ]),
        "SELECT count(*) FROM public.orders WHERE payload LIKE '%needle%'",
    )
    assert result["markdown"].startswith("## Execution plan")
    assert "Next" in result["markdown"]
    assert "ANALYZE is refused" in " ".join(result["notes"])


def test_analyze_lock_tree_builds_a_root_first_chain() -> None:
    runtime, made = make_runtime(LOCK_RESPONSES)
    result = TOOLS["analyze_lock_tree"](ToolContext(runtime=runtime), {})
    data = result.structured
    assert data["summary"]["blocked_sessions"] == 2
    assert data["summary"]["root_blockers"] == [101]
    assert data["summary"]["max_wait_seconds"] == 42.3
    chain = data["chains"][0]
    assert [node["pid"] for node in chain["nodes"]] == [101, 102, 103]
    assert [node["role"] for node in chain["nodes"]] == ["root", "relay", "blocked"]
    assert data["idle_in_transaction"][0]["pid"] == 101
    assert any("pg_cancel_backend(101)" in action for action in data["actions"])
    assert "Lock wait tree" in result.text
    assert "owner@example.com" not in json.dumps(data, ensure_ascii=False)
    assert made[0].closed


def test_analyze_lock_tree_says_so_when_nothing_waits() -> None:
    runtime, _ = make_runtime([("GROUP BY 1", STATE_ROWS)])
    result = TOOLS["analyze_lock_tree"](ToolContext(runtime=runtime), {})
    assert result.structured["summary"]["blocked_sessions"] == 0
    assert "No session is waiting" in result.text


def test_analyze_lock_tree_marks_a_long_wait_critical() -> None:
    rows = [dict(LOCK_ROWS[0], wait_seconds=200.0)]
    runtime, _ = make_runtime([("-- Blocking sessions", rows), ("GROUP BY 1", STATE_ROWS),
                               ("idle in transaction (aborted)", [])])
    result = TOOLS["analyze_lock_tree"](ToolContext(runtime=runtime), {})
    assert result.structured["summary"]["worst_severity"] == "critical"


RCA_RESPONSES = [
    ("-- Blocking sessions", LOCK_ROWS),
    ("idle in transaction (aborted)", IDLE_ROWS),
    ("current_setting('server_version')", [{
        "server_version": "16.2", "database": "demo", "max_connections": 100,
        "uptime_seconds": 86400, "sessions": 42, "active_sessions": 6,
        "measured_at": "2026-12-11T02:00:00+09:00"}]),
    ("backend_type = 'client backend'", [{"state": "active", "sessions": 6,
                                          "longest_query_seconds": 12.0}]),
    ("ORDER BY xact_seconds DESC", [{
        "pid": 101, "user": "batch", "app": "etl", "state": "idle in transaction",
        "xact_seconds": 320.0, "query_seconds": 300.0, "wait_event": "",
        "query": "UPDATE orders SET status = 'held'"}]),
    ("FROM pg_stat_database", [{
        "database": "demo", "xact_commit": 1000, "xact_rollback": 3, "deadlocks": 2,
        "temp_files": 40, "temp_bytes": 524288000, "blks_read": 900000, "blks_hit": 8100000,
        "cache_hit_pct": 90.0, "stats_reset": None}]),
    ("wait_event_type, wait_event, count(*)", [{"wait_event_type": "Lock",
                                                "wait_event": "transactionid", "sessions": 2}]),
    ("pg_stat_bgwriter", [{"checkpoints_timed": 10, "checkpoints_req": 4,
                           "buffers_clean": 100, "maxwritten_clean": 0, "buffers_alloc": 5000}]),
    ("pg_stat_user_tables", [{"relation": "orders", "seq_scan": 900, "idx_scan": 100,
                              "n_live_tup": 20000, "seq_pct": 90.0}]),
    ("GROUP BY 1", STATE_ROWS),
    ("pg_extension", []),
]


def test_rca_draft_ties_hypotheses_to_measurements() -> None:
    runtime, made = make_runtime(RCA_RESPONSES)
    result = TOOLS["generate_rca_draft"](ToolContext(runtime=runtime), {
        "symptoms": ["p99 latency 8s", "orders lock waits", "deploy at 01:15"],
        "incident_window": "2026-12-11 01:15-01:35 +09:00",
        "service": "orders-service",
    })
    data = result.structured
    assert data["measured"] is True
    assert data["evidence"]["server"]["sessions"] == 42
    assert data["evidence"]["locks"]["blocked_sessions"] == 2
    assert data["hypotheses"][0]["id"] == "lock_contention"
    assert data["hypotheses"][0]["confidence"] == "high"
    identifiers = {hypothesis["id"] for hypothesis in data["hypotheses"]}
    assert {"lock_contention", "idle_in_transaction", "cache_pressure", "temp_spill",
            "deadlock", "deploy_related"} <= identifiers
    for hypothesis in data["hypotheses"]:
        assert hypothesis["basis"]
        assert hypothesis["confirm_sql"]
    assert any("pg_stat_statements" in gap for gap in data["gaps"])
    assert data["mitigations"] and data["rollback"] and data["prevention"]
    for heading in ("# RCA draft", "## 3. Measured evidence", "## 4. Hypotheses",
                    "## 6. Mitigation checklist", "## 9. What this evidence cannot answer"):
        assert heading in result.text
    assert made[0].closed


def test_rca_draft_requires_symptoms() -> None:
    runtime, _ = make_runtime()
    with pytest.raises(ConfigError):
        TOOLS["generate_rca_draft"](ToolContext(runtime=runtime), {})


def test_rca_draft_is_honest_when_nothing_is_measured() -> None:
    runtime, _ = make_runtime([("GROUP BY 1", [])])
    result = TOOLS["generate_rca_draft"](ToolContext(runtime=runtime), {
        "symptoms": ["users report errors"]})
    data = result.structured
    assert data["hypotheses"][0]["id"] in ("application_side", "no_signal")
    assert any("not replayed" in gap for gap in data["gaps"])


def test_mysql_target_is_rejected_below_8() -> None:
    runtime, _ = make_runtime(engine="mysql", info={"server_version": "5.7.44",
                                                    "server_version_num": 50744})
    with pytest.raises(ConfigError) as error:
        TOOLS["diagnose_health"](ToolContext(runtime=runtime), {"checks": ["locks"]})
    assert "5.7" in str(error.value)
