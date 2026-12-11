"""The MCP side of db-doctor: JSON-RPC 2.0 over stdio, four read-only tools.

MCP's stdio transport is newline-delimited JSON-RPC 2.0: one JSON object per
line, no Content-Length header, and *nothing else* on stdout. This module
implements the server side of that protocol directly, so the package keeps its
zero-runtime-dependency promise and the wire behaviour can be asserted byte for
byte in tests. ``tests/integration/test_mcp_sdk_interop.py`` additionally drives
this server with the official ``mcp`` Python SDK client, so "it speaks MCP"
does not rest on our own client alone.

Implementing it by hand also keeps the failure modes boring: any exception
inside a tool becomes an ``isError`` result, never a dead server, and a stderr
log line never becomes a protocol frame.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from dataclasses import dataclass
from typing import IO, Any, Callable, Dict, List, Optional

from db_doctor import __version__
from db_doctor.errors import DbDoctorError
from db_doctor.mcp import schemas

LOG = logging.getLogger("db_doctor.mcp")

SERVER_NAME = "db-doctor-mcp"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
LATEST_PROTOCOL_VERSION = SUPPORTED_PROTOCOL_VERSIONS[0]

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
NOT_INITIALIZED = -32002


@dataclass
class ToolResult:
    """What a tool hands back: text for the model and data for a program."""

    text: str
    structured: Dict[str, Any]
    is_error: bool = False


@dataclass
class ToolContext:
    """Injected into tools so tests can swap the database and the clock."""

    runtime: Any
    logger: logging.Logger = LOG


class McpServer:
    """Protocol state and dispatch. No I/O: feed it a message, get an answer."""

    def __init__(self, runtime: Any, tools: Optional[Dict[str, Callable[..., ToolResult]]] = None,
                 name: str = SERVER_NAME, version: str = __version__):
        self.runtime = runtime
        self.tools = tools if tools is not None else _default_tools()
        self.name = name
        self.version = version
        self.initialized = False
        self.negotiated_version = LATEST_PROTOCOL_VERSION
        self.client_info: Dict[str, Any] = {}

    # ------------------------------------------------------------------ dispatch
    def handle(self, message: Any) -> Optional[Dict[str, Any]]:
        """Handle one decoded JSON-RPC message; ``None`` means "no response"."""
        if not isinstance(message, dict):
            return _error(None, INVALID_REQUEST, "a JSON-RPC message must be an object")
        if message.get("jsonrpc") != "2.0":
            request_id = message.get("id")
            return _error(request_id, INVALID_REQUEST, "jsonrpc must be exactly '2.0'")

        method = message.get("method")
        is_notification = "id" not in message
        request_id = message.get("id")

        if not isinstance(method, str):
            return None if is_notification else _error(request_id, INVALID_REQUEST, "method must be a string")
        params = message.get("params") or {}
        if not isinstance(params, dict):
            return None if is_notification else _error(request_id, INVALID_PARAMS, "params must be an object")

        if is_notification:
            self._notification(method, params)
            return None

        try:
            result = self._request(method, params)
        except _RpcError as exc:
            return _error(request_id, exc.code, exc.message, exc.data)
        except DbDoctorError as exc:
            # A tool that could not reach the database is an error result, not a
            # broken server: the model can read the message and try something else.
            return _error(request_id, INTERNAL_ERROR, str(exc))
        except Exception as exc:  # noqa: BLE001 - a bug must not kill the session
            LOG.exception("unhandled error in %s", method)
            return _error(request_id, INTERNAL_ERROR, f"{exc.__class__.__name__}: {exc}")
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    def _notification(self, method: str, params: Dict[str, Any]) -> None:
        if method == "notifications/initialized":
            self.initialized = True
            LOG.debug("client finished initialization")
        elif method == "notifications/cancelled":
            LOG.debug("client cancelled request %s", params.get("requestId"))
        elif method in ("notifications/roots/list_changed", "notifications/progress"):
            LOG.debug("notification %s ignored", method)
        else:
            LOG.debug("unknown notification %s ignored", method)

    def _request(self, method: str, params: Dict[str, Any]) -> Any:
        if method == "initialize":
            return self._initialize(params)
        if method == "ping":
            return {}
        if method in ("tools/list", "tools/call", "resources/list", "resources/templates/list",
                      "prompts/list", "logging/setLevel"):
            if not self.initialized and method in ("tools/call",):
                raise _RpcError(NOT_INITIALIZED, "server is not initialized: send initialize first")
        if method == "tools/list":
            return {"tools": schemas.TOOLS}
        if method == "tools/call":
            return self._call_tool(params)
        if method == "resources/list":
            return {"resources": []}
        if method == "resources/templates/list":
            return {"resourceTemplates": []}
        if method == "prompts/list":
            return {"prompts": []}
        if method == "logging/setLevel":
            return {}
        raise _RpcError(METHOD_NOT_FOUND, f"method not found: {method}")

    # ------------------------------------------------------------------ methods
    def _initialize(self, params: Dict[str, Any]) -> Dict[str, Any]:
        requested = params.get("protocolVersion")
        if requested in SUPPORTED_PROTOCOL_VERSIONS:
            self.negotiated_version = requested
        else:
            self.negotiated_version = LATEST_PROTOCOL_VERSION
        client = params.get("clientInfo") or {}
        if isinstance(client, dict):
            self.client_info = client
        self.initialized = True
        LOG.info("initialize from %s (protocol %s -> %s)",
                 client.get("name") or "unknown client", requested, self.negotiated_version)
        return {
            "protocolVersion": self.negotiated_version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": self.name, "title": "db-doctor", "version": self.version},
            "instructions": schemas.INSTRUCTIONS,
        }

    def _call_tool(self, params: Dict[str, Any]) -> Dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str) or not name:
            raise _RpcError(INVALID_PARAMS, "params.name must be a non-empty string")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            raise _RpcError(INVALID_PARAMS, "params.arguments must be an object")
        tool = self.tools.get(name)
        if tool is None:
            raise _RpcError(INVALID_PARAMS,
                            f"unknown tool {name!r}; available: {', '.join(sorted(self.tools))}")
        unknown = set(arguments) - set(_property_names(schemas.BY_NAME.get(name, {})))
        if unknown and name in schemas.BY_NAME:
            raise _RpcError(INVALID_PARAMS,
                            f"unknown argument(s) for {name}: {', '.join(sorted(unknown))}")

        started = time.perf_counter()
        try:
            result = tool(ToolContext(runtime=self.runtime), arguments)
        except DbDoctorError as exc:
            elapsed = round((time.perf_counter() - started) * 1000, 1)
            LOG.warning("tool %s refused/failed in %sms: %s", name, elapsed, exc)
            return _tool_error(str(exc), exc, elapsed)
        except TypeError as exc:
            raise _RpcError(INVALID_PARAMS, f"bad arguments for {name}: {exc}") from exc
        except Exception as exc:  # noqa: BLE001
            LOG.exception("tool %s crashed", name)
            elapsed = round((time.perf_counter() - started) * 1000, 1)
            return _tool_error(f"{exc.__class__.__name__}: {exc}", None, elapsed)

        elapsed = round((time.perf_counter() - started) * 1000, 1)
        LOG.info("tool %s ok in %sms", name, elapsed)
        return {
            "content": [{"type": "text", "text": result.text}],
            "structuredContent": result.structured,
            "isError": bool(result.is_error),
        }


class _RpcError(Exception):
    def __init__(self, code: int, message: str, data: Any = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


def _property_names(tool: Dict[str, Any]) -> List[str]:
    return list(((tool.get("inputSchema") or {}).get("properties") or {}).keys())


def _error(request_id: Any, code: int, message: str, data: Any = None) -> Dict[str, Any]:
    error: Dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": error}


def _tool_error(message: str, exc: Optional[BaseException], elapsed_ms: float) -> Dict[str, Any]:
    structured: Dict[str, Any] = {"error": message}
    if isinstance(exc, DbDoctorError) and hasattr(exc, "rule"):
        structured["rule"] = getattr(exc, "rule", "")
        structured["hint"] = getattr(exc, "hint", "")
    return {
        "content": [{"type": "text", "text": message + (
            f"\n\nhint: {getattr(exc, 'hint', '')}" if getattr(exc, "hint", "") else "")}],
        "structuredContent": structured,
        "isError": True,
    }


def _default_tools() -> Dict[str, Callable[..., ToolResult]]:
    from db_doctor.mcp import tools

    return tools.TOOLS


# ---------------------------------------------------------------------- stdio
def serve(server: McpServer, stdin: IO[str], stdout: IO[str]) -> int:
    """Read JSON-RPC lines from ``stdin`` and answer on ``stdout`` until EOF."""
    LOG.info("db-doctor-mcp %s ready on stdio (%s tools)", server.version, len(server.tools))
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError as exc:
            _write(stdout, _error(None, PARSE_ERROR, f"invalid JSON: {exc}"))
            continue
        response = server.handle(message)
        if response is not None:
            _write(stdout, response)
    LOG.info("stdin closed; exiting")
    return 0


def _write(stdout: IO[str], payload: Dict[str, Any]) -> None:
    stdout.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str) + "\n")
    stdout.flush()


def redirect_stdout_guard() -> IO[str]:
    """Return a private handle for protocol frames and send stray prints to stderr.

    A single ``print`` in library code would corrupt the JSON-RPC stream and the
    client would disconnect with a parse error. Instead, fd 1 is duplicated for
    the protocol writer and fd 1 itself is pointed at stderr, so any accidental
    output lands in the log where it belongs.
    """
    protocol_fd = os.dup(1)
    os.dup2(2, 1)
    sys.stdout = sys.stderr  # type: ignore[assignment]
    return os.fdopen(protocol_fd, "w", encoding="utf-8", buffering=1)
