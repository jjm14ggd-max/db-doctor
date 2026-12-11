"""Regenerate the MCP example outputs in this directory against a real server.

    PG_DSN=postgresql://postgres@127.0.0.1:5432/postgres python examples/mcp/generate.py

It builds a deliberately sick schema (bloat, duplicate index, full scans, a
three-level lock chain, an idle-in-transaction session), starts ``db-doctor-mcp``
exactly the way a client does, and writes the tool output it receives:

    diagnose-health.md   the Markdown half of diagnose_health
    lock-tree.md         analyze_lock_tree while three sessions are blocked
    explain-slow-query.md  explain_slow_query on a full-scan statement
    rca-draft.md         generate_rca_draft for a made-up incident
    stdio-session.jsonl  the raw JSON-RPC frames of initialize, tools/list,
                         a tool call and a refused tool call

Everything is real output; nothing in the .md files is hand-written. The schema
is dropped only if it already existed, and the script never writes outside it.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import psycopg

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
DSN = os.environ.get("PG_DSN", "postgresql://postgres@127.0.0.1:5432/postgres")
SCHEMA = "mcp_demo"


def build_schema() -> None:
    conn = psycopg.connect(DSN, autocommit=True)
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
    conn.execute(f"""
        CREATE TABLE {SCHEMA}.events (
            id         bigserial PRIMARY KEY,
            order_id   integer,
            kind       text,
            detail     text,
            created_at timestamptz DEFAULT now()
        )
    """)
    conn.execute(f"ALTER TABLE {SCHEMA}.orders SET (autovacuum_enabled = false)")
    conn.execute(f"""
        INSERT INTO {SCHEMA}.orders (customer_id, email, status, amount, payload)
        SELECT i % 500, 'buyer' || i || '@example.com', 'paid', i * 1.1, repeat('x', 180)
        FROM generate_series(1, 30000) i
    """)
    conn.execute(f"""
        INSERT INTO {SCHEMA}.events (order_id, kind, detail)
        SELECT (i % 30000) + 1, 'click', repeat('y', 120) FROM generate_series(1, 60000) i
    """)
    conn.execute(f"INSERT INTO {SCHEMA}.orders (customer_id, email, status, amount) VALUES "
                 f"(1, 'lock-holder@example.com', 'held', 1.0),"
                 f"       (2, 'lock-wait-1@example.com', 'held', 1.0),"
                 f"       (3, 'lock-wait-2@example.com', 'held', 1.0)")
    conn.execute(f"CREATE INDEX idx_demo_customer ON {SCHEMA}.orders (customer_id)")
    conn.execute(f"CREATE INDEX idx_demo_customer_dup ON {SCHEMA}.orders (customer_id)")
    conn.execute(f"CREATE INDEX idx_demo_status ON {SCHEMA}.orders (status)")
    conn.execute(f"DELETE FROM {SCHEMA}.orders WHERE id % 3 = 0")
    conn.execute(f"ANALYZE {SCHEMA}.orders")
    conn.close()


class Client:
    def __init__(self) -> None:
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "db_doctor.mcp", "--dsn", DSN, "--log-level", "ERROR",
             "--statement-timeout", "10"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, bufsize=1, cwd=str(ROOT),
            env={**os.environ, "PYTHONPATH": str(ROOT)},
        )
        self.frames: list[dict] = []
        self._id = 0

    def send(self, message: dict) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def read(self) -> dict:
        assert self.proc.stdout is not None
        line = self.proc.stdout.readline()
        if not line:
            raise RuntimeError("server closed: " + (self.proc.stderr.read() if self.proc.stderr else ""))
        frame = json.loads(line)
        self.frames.append(frame)
        return frame

    def request(self, method: str, params: dict | None = None) -> dict:
        self._id += 1
        message = {"jsonrpc": "2.0", "id": self._id, "method": method}
        if params is not None:
            message["params"] = params
        self.send(message)
        while True:
            frame = self.read()
            if frame.get("id") == self._id:
                return frame

    def initialize(self) -> dict:
        result = self.request("initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "generate-examples", "version": "0.2.0"},
        })
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return result

    def call(self, name: str, arguments: dict) -> dict:
        started = time.perf_counter()
        result = self.request("tools/call", {"name": name, "arguments": arguments})
        print(f"  {name}: {round((time.perf_counter() - started) * 1000)}ms, "
              f"{len(result['result'].get('content', [{}])[0].get('text', ''))} chars")
        return result

    def close(self) -> None:
        if self.proc.stdin:
            self.proc.stdin.close()
        self.proc.wait(timeout=10)


def write(name: str, text: str) -> None:
    (HERE / name).write_text(text, encoding="utf-8")
    print(f"  wrote {name} ({len(text)} chars)")


def main() -> int:
    print(f"building {SCHEMA} on {DSN}")
    build_schema()

    client = Client()
    transcript_start = len(client.frames)
    client.initialize()
    tools = client.request("tools/list")
    print(f"  tools/list: {len(tools['result']['tools'])} tools")

    health = client.call("diagnose_health", {"checks": ["all"], "top": 5})
    write("diagnose-health.md", health["result"]["content"][0]["text"])

    explain = client.call("explain_slow_query", {
        "sql": f"SELECT count(*) FROM {SCHEMA}.orders WHERE payload LIKE '%needle%'",
        "include_plan": True,
    })
    write("explain-slow-query.md", explain["result"]["content"][0]["text"])
    write("explain-slow-query-plan.json",
          json.dumps(explain["result"]["structuredContent"]["plan"], indent=1, ensure_ascii=False))

    # A real three-level lock chain: a holder that goes idle inside its transaction
    # and two sessions queued behind it.
    holder = psycopg.connect(DSN, autocommit=False)
    holder.execute(f"UPDATE {SCHEMA}.orders SET status = 'held' WHERE id = 1")
    waiters = []

    def blocked(label: str) -> None:
        connection = psycopg.connect(DSN, autocommit=False)
        waiters.append(connection)
        try:
            connection.execute(f"UPDATE {SCHEMA}.orders SET status = '{label}' WHERE id = 1")
            connection.commit()
        except Exception:  # noqa: BLE001 - rolled back at the end
            pass

    threads = [threading.Thread(target=blocked, args=(f"w{index}",), daemon=True) for index in (1, 2)]
    for thread in threads:
        thread.start()
        time.sleep(0.5)
    time.sleep(1.0)
    try:
        locks = client.call("analyze_lock_tree", {})
        write("lock-tree.md", locks["result"]["content"][0]["text"])
        rca = client.call("generate_rca_draft", {
            "symptoms": [
                "01:20부터 checkout API p99 8s (평소 200ms)",
                "orders 테이블 락 대기 급증, 01:15 orders-service 배포",
                "01:24 결제 실패 500 응답 증가",
            ],
            "incident_window": "2026-12-11 01:15-01:35 +09:00",
            "service": "orders-service",
        })
        write("rca-draft.md", rca["result"]["content"][0]["text"])
    finally:
        holder.rollback()
        holder.close()
        for connection in waiters:
            connection.rollback()
            connection.close()
        for thread in threads:
            thread.join(timeout=3)

    refused = client.call("explain_slow_query", {
        "sql": f"DELETE FROM {SCHEMA}.orders WHERE id = 1"})
    assert refused["result"]["isError"] is True

    frames = client.frames[transcript_start:]
    # keep the transcript readable: the plan JSON is already on its own file
    for frame in frames:
        result = frame.get("result") or {}
        structured = result.get("structuredContent")
        if isinstance(structured, dict) and "plan" in structured:
            structured["plan"] = "<omitted: see explain-slow-query-plan.json>"
    (HERE / "stdio-session.jsonl").write_text(
        "\n".join(json.dumps(frame, ensure_ascii=False) for frame in frames) + "\n",
        encoding="utf-8")
    print(f"  wrote stdio-session.jsonl ({len(frames)} frames)")
    client.close()
    print("done")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
