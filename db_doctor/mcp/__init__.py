"""MCP server for db-doctor: read-only database diagnostics an agent can call.

    python -m db_doctor.mcp --dsn postgresql://app@db:5432/orders

The package implements the MCP stdio transport itself (JSON-RPC 2.0, one object
per line) and exposes four tools: ``diagnose_health``, ``explain_slow_query``,
``analyze_lock_tree`` and ``generate_rca_draft``.
"""

from __future__ import annotations

from db_doctor.mcp.protocol import (  # noqa: F401
    SUPPORTED_PROTOCOL_VERSIONS,
    McpServer,
    ToolResult,
    serve,
)
from db_doctor.mcp.tools import Runtime  # noqa: F401

__all__ = ["McpServer", "ToolResult", "Runtime", "serve", "SUPPORTED_PROTOCOL_VERSIONS"]
