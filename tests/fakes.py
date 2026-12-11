"""A driver stand-in for the MCP tests: answers by SQL marker, records what ran."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence, Tuple


class ScriptedConnection:
    engine = "postgres"

    def __init__(self, responses: Sequence[Tuple[str, List[dict]]] = (), engine: str = "postgres",
                 info: Optional[Dict[str, Any]] = None):
        self.engine = engine
        self.responses = list(responses)
        self.executed: List[str] = []
        self.closed = False
        self.info: Dict[str, Any] = {
            "database": "demo",
            "user": "app",
            "host": "db.internal",
            "port": 5432,
            "server_version": "16.2",
            "server_version_num": 160002,
            "read_only": "on",
        }
        if info:
            self.info.update(info)

    def execute(self, sql: str, expect_rows: bool = True) -> List[Dict[str, Any]]:
        self.executed.append(sql)
        lowered = sql.lower()
        for marker, rows in self.responses:
            if marker.lower() in lowered:
                return [dict(row) for row in rows]
        return []

    def close(self) -> None:
        self.closed = True


def make_runtime(responses=(), engine="postgres", info=None, **runtime_kwargs):
    """Build a Runtime whose every connection is a ScriptedConnection."""
    from db_doctor.mcp.tools import Runtime

    made: List[ScriptedConnection] = []

    def factory(dsn, **kwargs):
        connection = ScriptedConnection(responses, engine=engine, info=info)
        made.append(connection)
        return connection

    kwargs = dict(default_target="postgresql://app@db.internal:5432/demo")
    kwargs.update(runtime_kwargs)
    runtime = Runtime(connection_factory=factory, **kwargs)
    return runtime, made
