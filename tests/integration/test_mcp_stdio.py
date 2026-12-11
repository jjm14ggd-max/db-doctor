"""End-to-end test of ``db-doctor-mcp`` against a real PostgreSQL server.

A real subprocess is launched exactly the way Claude Desktop or Cursor launches
it, and every frame is written and read by hand over stdio: that is the only way
to prove the transport (one JSON object per line, nothing else on stdout), the
handshake, ``tools/list`` and ``tools/call``.

The suite also builds a sick schema of its own - a bloated table, a 3-level lock
chain, an idle-in-transaction session - so the tools are exercised on the
problems they claim to find, not on a happy path.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit, urlunsplit

import pytest

psycopg = pytest.importorskip("psycopg")

pytestmark = pytest.mark.integration

DSN = os.environ.get("DB_DOCTOR_TEST_DSN", "")
SCHEMA = "db_doctor_mcp_it"
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="session")
def dsn() -> str:
    if not DSN:
        pytest.skip("set DB_DOCTOR_TEST_DSN to run the MCP integration tests")
    return DSN


@pytest.fixture(scope="session")
def sick_database(dsn: str) -> str:
    """A schema with the problems the tools are supposed to diagnose."""
    conn = psycopg.connect(dsn, autocommit=True)
    conn.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
    conn.execute(f"CREATE SCHEMA {SCHEMA}")
    conn.execute(f"""
        CREATE TABLE {SCHEMA}.orders (
            id          serial PRIMARY KEY,
            customer_id integer,
            email       text,
            status      text,
            amount      numeric(12,2),
            created_at  timestamptz DEFAULT now(),
            payload     text
        )
    """)
    conn.execute(f"ALTER TABLE {SCHEMA}.orders SET (autovacuum_enabled = false)")
    conn.execute(f"""
        INSERT INTO {SCHEMA}.orders (id, customer_id, email, status, amount, payload)
        SELECT i, i % 100, 'user' || i || '@example.com', 'paid', i * 1.1, repeat('x', 200)
        FROM generate_series(1, 20000) i
    """)
    conn.execute(f"INSERT INTO {SCHEMA}.orders (id, customer_id, email, status, amount) "
                 f"VALUES (900001, 1, 'lock@example.com', 'lock', 1.0),"
                 f"       (900002, 1, 'lock2@example.com', 'lock', 1.0),"
                 f"       (900003, 1, 'lock3@example.com', 'lock', 1.0)")
    conn.execute(f"CREATE INDEX idx_mcp_customer ON {SCHEMA}.orders (customer_id)")
    conn.execute(f"CREATE INDEX idx_mcp_customer_dup ON {SCHEMA}.orders (customer_id)")
    conn.execute(f"CREATE INDEX idx_mcp_status ON {SCHEMA}.orders (status)")
    conn.execute(f"DELETE FROM {SCHEMA}.orders WHERE id % 3 = 0")
    conn.execute(f"ANALYZE {SCHEMA}.orders")
    conn.close()
    return SCHEMA


class McpClient:
    """A minimal MCP stdio client: the bytes a real client would send, nothing more."""

    def __init__(self, args: List[str], env: Optional[Dict[str, str]] = None):
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "db_doctor.mcp", *args],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
            cwd=str(ROOT),
            env={**os.environ, "PYTHONPATH": str(ROOT), **(env or {})},
        )
        self.raw_lines: List[str] = []
        self._next_id = 0

    # -- transport ---------------------------------------------------------
    def _send(self, message: Dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def _read(self) -> Dict[str, Any]:
        assert self.proc.stdout is not None
        line = self.proc.stdout.readline()
        if not line:
            stderr = ""
            if self.proc.stderr is not None:
                stderr = self.proc.stderr.read()[-3000:]
            raise AssertionError(f"server closed stdout; stderr:\n{stderr}")
        self.raw_lines.append(line)
        return json.loads(line)

    def notify(self, method: str, params: Optional[Dict[str, Any]] = None) -> None:
        message: Dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        self._send(message)

    def request(self, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        self._next_id += 1
        request_id = self._next_id
        message = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            message["params"] = params
        self._send(message)
        while True:
            response = self._read()
            if response.get("id") == request_id:
                return response

    # -- MCP helpers -------------------------------------------------------
    def initialize(self, version: str = "2025-06-18") -> Dict[str, Any]:
        response = self.request("initialize", {
            "protocolVersion": version,
            "capabilities": {},
            "clientInfo": {"name": "pytest", "version": "1.0"},
        })
        self.notify("notifications/initialized")
        return response

    def call_tool(self, name: str, arguments: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self.request("tools/call", {"name": name, "arguments": arguments or {}})

    def close(self) -> int:
        if self.proc.stdin is not None and not self.proc.stdin.closed:
            self.proc.stdin.close()
        try:
            return self.proc.wait(timeout=10)
        finally:
            if self.proc.stderr is not None:
                self.proc.stderr.close()


@pytest.fixture
def client(dsn: str):
    proc = McpClient(["--dsn", dsn, "--log-level", "ERROR", "--statement-timeout", "5"])
    proc.initialize()
    try:
        yield proc
    finally:
        proc.close()


# ------------------------------------------------------------------ handshake
def test_initialize_negotiates_and_identifies(dsn: str) -> None:
    client = McpClient(["--dsn", dsn, "--log-level", "ERROR"])
    try:
        response = client.initialize("2025-06-18")
        result = response["result"]
        assert result["protocolVersion"] in ("2025-06-18", "2025-03-26", "2024-11-05")
        assert result["serverInfo"]["name"] == "db-doctor-mcp"
        assert result["serverInfo"]["version"].count(".") >= 1
        assert result["capabilities"]["tools"]["listChanged"] is False
        assert "read-only" in result["instructions"]
        # Every line on stdout is a JSON-RPC frame; nothing else is allowed there.
        for line in client.raw_lines:
            json.loads(line)
    finally:
        client.close()


def test_old_protocol_version_is_echoed(dsn: str) -> None:
    client = McpClient(["--dsn", dsn, "--log-level", "ERROR"])
    try:
        result = client.initialize("2024-11-05")["result"]
        assert result["protocolVersion"] == "2024-11-05"
    finally:
        client.close()


def test_unknown_method_and_bad_json(dsn: str) -> None:
    client = McpClient(["--dsn", dsn, "--log-level", "ERROR"])
    try:
        client.initialize()
        response = client.request("does/not/exist")
        assert response["error"]["code"] == -32601
        assert client.proc.stdin is not None
        client.proc.stdin.write("{not json}\n")
        client.proc.stdin.flush()
        error = client._read()
        assert error["error"]["code"] == -32700
        # the server is still alive after both failures
        assert client.request("ping")["result"] == {}
    finally:
        client.close()


def test_tools_list_contract(client: McpClient) -> None:
    response = client.request("tools/list")
    tools = {tool["name"]: tool for tool in response["result"]["tools"]}
    assert set(tools) == {"diagnose_health", "explain_slow_query", "analyze_lock_tree",
                          "generate_rca_draft"}
    for name in ("diagnose_health", "analyze_lock_tree"):
        assert "dsn_or_profile" in tools[name]["inputSchema"]["properties"]
    assert tools["explain_slow_query"]["inputSchema"]["required"] == ["sql"]
    assert tools["generate_rca_draft"]["inputSchema"]["required"] == ["symptoms"]
    for tool in tools.values():
        assert tool["annotations"]["readOnlyHint"] is True
        assert tool["annotations"]["destructiveHint"] is False
        assert tool["description"]


# --------------------------------------------------------------------- tools
def test_diagnose_health_against_real_server(client: McpClient, sick_database: str) -> None:
    response = client.call_tool("diagnose_health", {
        "checks": ["locks", "indexes", "bloat", "cache", "seqscan"], "top": 5})
    result = response["result"]
    assert result["isError"] is False
    data = result["structuredContent"]
    assert data["engine"] == "postgres"
    assert data["server_version"].startswith("16.")
    assert isinstance(data["score"], int)
    assert data["read_only"] is True
    assert {check["check"] for check in data["checks"]} == {
        "locks", "indexes", "bloat", "cache", "seqscan"}
    assert "db-doctor report" in result["content"][0]["text"]
    assert data["exit_code"] in (0, 1, 2)


def test_lock_tree_reports_the_chain_and_masks_the_query(client: McpClient,
                                                         dsn: str, sick_database: str) -> None:
    holder = psycopg.connect(dsn, autocommit=False)
    holder.execute(
        f"UPDATE {SCHEMA}.orders SET status = 'held' /* pii: holder@example.com */ WHERE id = 900001")
    stop = threading.Event()

    def blocked(identifier: int) -> None:
        conn = psycopg.connect(dsn, autocommit=False)
        try:
            conn.execute(f"UPDATE {SCHEMA}.orders SET status = 'w{identifier}' WHERE id = 900001")
            conn.commit()
        except Exception:  # noqa: BLE001 - the transaction is cancelled at teardown
            pass
        finally:
            conn.close()

    threads = [threading.Thread(target=blocked, args=(index,), daemon=True) for index in (1, 2)]
    for thread in threads:
        thread.start()
        time.sleep(0.4)
    try:
        result = client.call_tool("analyze_lock_tree", {})["result"]
        data = result["structuredContent"]
        assert result["isError"] is False
        assert data["summary"]["blocked_sessions"] >= 1
        chain = data["chains"][0]
        assert chain["root_pid"] in data["summary"]["root_blockers"]
        assert len(chain["nodes"]) >= 2
        assert chain["nodes"][0]["role"] == "root"
        assert chain["wait_seconds"] > 0
        text = result["content"][0]["text"]
        assert "holder@example.com" not in text
        assert "***" in text
    finally:
        stop.set()
        holder.rollback()
        holder.close()
        for thread in threads:
            thread.join(timeout=5)


def test_explain_slow_query_reports_a_sequential_scan(client: McpClient, sick_database: str) -> None:
    result = client.call_tool("explain_slow_query", {
        "sql": f"SELECT count(*) FROM {SCHEMA}.orders WHERE payload LIKE '%needle%'",
    })["result"]
    assert result["isError"] is False
    data = result["structuredContent"]
    assert data["engine"] == "postgres"
    assert data["analyzed"] is False
    assert data["summary"]["seq_scans"] >= 1
    codes = {finding["code"] for finding in data["findings"]}
    assert "sequential_scan" in codes
    assert any(row["relation"] == "orders" for row in data["relations"])
    assert any("idx_mcp_status" in str(index) for index in data["existing_indexes"])
    assert "estimated" in result["content"][0]["text"].lower()


@pytest.mark.parametrize("statement,rule", [
    ("DELETE FROM {schema}.orders", "not_read"),
    ("SELECT 1; DROP TABLE {schema}.orders", "multi_statement"),
    ("SELECT pg_sleep(5)", "forbidden_function"),
    ("SELECT * FROM {schema}.orders FOR UPDATE", "locking_read"),
    ("SELECT * INTO {schema}.copy_of_orders FROM {schema}.orders", "select_into"),
    ("TRUNCATE {schema}.orders", "not_read"),
])
def test_guardrails_refuse_before_connecting(client: McpClient, sick_database: str,
                                             statement: str, rule: str) -> None:
    result = client.call_tool("explain_slow_query", {"sql": statement.format(schema=SCHEMA)})["result"]
    assert result["isError"] is True
    assert result["structuredContent"]["rule"] == rule
    assert "hint" in result["structuredContent"]


def test_a_write_word_inside_a_literal_is_not_a_write(client: McpClient,
                                                    sick_database: str) -> None:
    """The guard reads tokens, not substrings: a literal may say DELETE."""
    result = client.call_tool("explain_slow_query", {
        "sql": f"SELECT * FROM {SCHEMA}.orders WHERE status = 'delete from orders'",
    })["result"]
    assert result["isError"] is False
    assert result["structuredContent"]["engine"] == "postgres"


def test_connection_string_password_is_never_echoed(dsn: str, sick_database: str) -> None:
    """Whatever the authentication outcome, the password must not reach the wire.

    On a server that trusts local connections the call succeeds and the target is
    redacted; on one that asks for a password the login fails, and the failure
    message is redacted too. Both paths are asserted, so the test is meaningful in
    a CI service container and on a developer's trust-auth cluster alike.
    """
    if "://" not in dsn or "@" not in dsn:
        pytest.skip("DSN has no userinfo to add a password to")
    secret = "sup3r-s3cret-9f2a"
    parts = urlsplit(dsn)
    netloc = f"{parts.username}:{secret}@{parts.hostname}"
    if parts.port:
        netloc += f":{parts.port}"
    secret_dsn = urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
    client = McpClient(["--dsn", secret_dsn, "--log-level", "ERROR"])
    try:
        client.initialize()
        result = client.call_tool("diagnose_health", {"checks": ["locks"]})["result"]
        blob = json.dumps(result, ensure_ascii=False)
        assert secret not in blob
        assert "********" in blob  # either the redacted target or the redacted error
        for line in client.raw_lines:
            assert secret not in line
        if not result["isError"]:
            assert result["structuredContent"]["target"].startswith("postgresql://")
            assert "********" in result["structuredContent"]["target"]
    finally:
        client.close()


def test_rca_draft_has_evidence_hypotheses_and_gaps(client: McpClient, sick_database: str) -> None:
    result = client.call_tool("generate_rca_draft", {
        "symptoms": ["checkout API p99 went from 200ms to 8s", "orders database lock waits"],
        "incident_window": "2026-12-11 01:15-01:35 +09:00",
        "service": "orders-service",
    })["result"]
    assert result["isError"] is False
    data = result["structuredContent"]
    assert data["measured"] is True
    assert data["evidence"]["server"]["server_version"].startswith("16.")
    assert data["hypotheses"]
    assert all(hypothesis["confirm_sql"] for hypothesis in data["hypotheses"])
    assert data["gaps"]
    text = result["content"][0]["text"]
    for heading in ("# RCA draft", "## 3. Measured evidence", "## 4. Hypotheses",
                    "## 6. Mitigation checklist", "## 9. What this evidence cannot answer"):
        assert heading in text


def test_profile_name_resolves_without_a_dsn_on_the_command_line(dsn: str,
                                                               sick_database: str,
                                                               tmp_path: Path) -> None:
    profiles = tmp_path / "profiles.json"
    profiles.write_text(json.dumps({"it": dsn}), encoding="utf-8")
    os.chmod(profiles, 0o600)
    client = McpClient(["--profiles", str(profiles), "--log-level", "ERROR"])
    try:
        client.initialize()
        result = client.call_tool("diagnose_health", {"dsn_or_profile": "it", "checks": ["locks"]})["result"]
        assert result["isError"] is False
        assert result["structuredContent"]["target_source"] == "profile:it"
        missing = client.call_tool("diagnose_health", {"dsn_or_profile": "nope"})["result"]
        assert missing["isError"] is True
        assert "unknown profile" in missing["content"][0]["text"]
    finally:
        client.close()


def test_pinned_target_refuses_another_dsn(dsn: str, sick_database: str) -> None:
    client = McpClient(["--dsn", dsn, "--pin-target", "--log-level", "ERROR"])
    try:
        client.initialize()
        result = client.call_tool("diagnose_health", {"dsn_or_profile": dsn})["result"]
        assert result["isError"] is True
        assert "pin-target" in result["content"][0]["text"]
    finally:
        client.close()


def test_server_exits_cleanly_on_eof(dsn: str) -> None:
    client = McpClient(["--dsn", dsn, "--log-level", "ERROR"])
    client.initialize()
    assert client.close() == 0


def test_statement_timeout_is_reported_and_applied(dsn: str, sick_database: str) -> None:
    client = McpClient(["--dsn", dsn, "--statement-timeout", "2", "--log-level", "ERROR"])
    try:
        client.initialize()
        result = client.call_tool("diagnose_health", {"checks": ["locks"]})["result"]
        assert result["structuredContent"]["statement_timeout_seconds"] == 2.0
        # A planning-heavy statement must still come back, not hang the server.
        heavy = "SELECT * FROM " + ", ".join(
            f"(SELECT {index} AS c{index}) AS t{index}" for index in range(1, 15))
        response = client.call_tool("explain_slow_query", {"sql": heavy})["result"]
        assert "content" in response
    finally:
        client.close()
