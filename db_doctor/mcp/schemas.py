"""MCP tool definitions: the JSON Schema a client sees in ``tools/list``.

The descriptions are written for a model that has to decide *when* to call the
tool, not just what the parameters are. Every tool is annotated
``readOnlyHint: true``: none of them writes, and the only statement that reaches
the database from a caller is checked by :mod:`db_doctor.guard` first.
"""

from __future__ import annotations

from typing import Any, Dict, List

from db_doctor import checks as registry

DSN_PROPERTY = {
    "type": "string",
    "description": (
        "PostgreSQL/MySQL connection string, or the name of a profile configured for "
        "this server (for example 'prod'). Omit it to use the server's default target."
    ),
}

READ_ONLY_ANNOTATIONS = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

CHECK_NAMES = list(registry.keys())


def _schema(properties: Dict[str, Any], required: List[str]) -> Dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


TOOLS: List[Dict[str, Any]] = [
    {
        "name": "diagnose_health",
        "title": "Diagnose database health",
        "description": (
            "Run db-doctor's six read-only checks (locks, transactions, indexes, bloat, cache, "
            "seqscan) against a database and return a scored, structured health report plus a "
            "Markdown summary. Use this first when an incident is reported or when you need a "
            "baseline: it answers who is blocking whom, what has run too long, which indexes are "
            "dead weight, which tables are bloated, whether the cache is working and which tables "
            "are read by full scans. Every statement is a SELECT inside a read-only session with "
            "statement_timeout; passwords and personal data are masked in the result."
        ),
        "inputSchema": _schema(
            {
                "dsn_or_profile": DSN_PROPERTY,
                "checks": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Subset of checks to run: " + ", ".join(CHECK_NAMES) + ", or ['all'] "
                        "(default: all)."
                    ),
                },
                "top": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 50,
                    "description": "Rows per finding table in the report (default 10).",
                },
            },
            [],
        ),
        "annotations": dict(READ_ONLY_ANNOTATIONS, title="Diagnose database health"),
    },
    {
        "name": "explain_slow_query",
        "title": "Explain a slow query",
        "description": (
            "Validate that a statement is a single read-only SELECT, then return its execution "
            "plan (PostgreSQL: EXPLAIN with BUFFERS, never ANALYZE; MySQL: EXPLAIN FORMAT=JSON) "
            "with diagnosis points: sequential scans on large tables, nested loops over too many "
            "rows, sorts that may spill, filters without a matching index, and the indexes that "
            "already exist on the referenced tables. The statement is refused before connecting "
            "if it contains a write, DDL, a second statement, SELECT INTO, FOR UPDATE, pg_sleep or "
            "another side-effecting function. It never executes the query itself."
        ),
        "inputSchema": _schema(
            {
                "sql": {
                    "type": "string",
                    "description": "One SELECT (or WITH ... SELECT) statement to explain.",
                },
                "dsn_or_profile": DSN_PROPERTY,
                "include_plan": {
                    "type": "boolean",
                    "description": "Include the raw plan JSON in the result (default true).",
                },
            },
            ["sql"],
        ),
        "annotations": dict(READ_ONLY_ANNOTATIONS, title="Explain a slow query"),
    },
    {
        "name": "analyze_lock_tree",
        "title": "Analyze the lock wait tree",
        "description": (
            "Return the blocking tree as data: every blocked session, the session(s) blocking it, "
            "the lock mode and object, the wait time, the full chain from the root blocker, and "
            "idle-in-transaction sessions that hold a snapshot while doing nothing. Use it when "
            "queries hang, a deploy stalls on a DDL lock, or diagnose_health reported a lock wait. "
            "The answer names the root blocker: that single session is the one to inspect, cancel "
            "or terminate by hand - this tool never cancels anything."
        ),
        "inputSchema": _schema(
            {
                "dsn_or_profile": DSN_PROPERTY,
                "include_idle_in_transaction": {
                    "type": "boolean",
                    "description": "Also list idle-in-transaction sessions (default true).",
                },
            },
            [],
        ),
        "annotations": dict(READ_ONLY_ANNOTATIONS, title="Analyze the lock wait tree"),
    },
    {
        "name": "generate_rca_draft",
        "title": "Generate an incident RCA draft",
        "description": (
            "Collect measured evidence around an incident window - lock waits, long and idle "
            "transactions, cache hit ratio, temp-file spills, deadlocks, connection saturation, "
            "wait-event distribution, optional pg_stat_statements - and combine it with the "
            "symptoms you pass to produce an RCA draft in Markdown: a measured-metrics table, "
            "ranked hypotheses with the evidence for and against each, confirmation SQL, a "
            "mitigation checklist, a rollback note and the questions the data cannot answer. "
            "The draft states what was measured and when; it does not invent a timeline."
        ),
        "inputSchema": _schema(
            {
                "symptoms": {
                    "type": ["array", "string"],
                    "items": {"type": "string"},
                    "description": (
                        "What was observed, one item per symptom: 'p99 latency 8s from 01:20', "
                        "'checkout API 500s', 'deploy of orders-service at 01:15', 'locks on orders'."
                    ),
                },
                "incident_window": {
                    "type": "string",
                    "description": (
                        "When it happened, as free text or ISO-8601, e.g. "
                        "'2026-12-11 01:15-01:35 +09:00' (default: last 60 minutes)."
                    ),
                },
                "dsn_or_profile": DSN_PROPERTY,
                "service": {
                    "type": "string",
                    "description": "Optional service or team name to put in the draft header.",
                },
            },
            ["symptoms"],
        ),
        "annotations": dict(READ_ONLY_ANNOTATIONS, title="Generate an incident RCA draft"),
    },
]

TOOL_NAMES = [tool["name"] for tool in TOOLS]
BY_NAME = {tool["name"]: tool for tool in TOOLS}

INSTRUCTIONS = (
    "db-doctor exposes read-only PostgreSQL/MySQL diagnostics. A typical incident flow: "
    "diagnose_health for a baseline, analyze_lock_tree when sessions are blocked, "
    "explain_slow_query for the statement that is slow, then generate_rca_draft to assemble the "
    "evidence into an RCA. Nothing here writes: writes, DDL, multiple statements and "
    "side-effecting functions are refused before a connection is opened, sessions are read-only "
    "with statement_timeout, and passwords and personal data are masked in every result. "
    "Recommendations are text; a human runs any cancel, kill, index or configuration change."
)
