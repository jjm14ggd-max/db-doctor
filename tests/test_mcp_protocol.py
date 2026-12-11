"""The MCP wire protocol, without a database: framing, dispatch, errors."""

from __future__ import annotations

import io
import json

from db_doctor.errors import GuardrailError
from db_doctor.mcp import schemas
from db_doctor.mcp.protocol import (
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    McpServer,
    ToolResult,
    serve,
)
from tests.fakes import make_runtime


def build_server(**tool_kwargs) -> McpServer:
    runtime, _ = make_runtime()
    tools = {
        name: (lambda ctx, args, _name=name: ToolResult(
            text=f"{_name} ok", structured={"tool": _name, "arguments": args}))
        for name in schemas.TOOL_NAMES
    }
    tools.update(tool_kwargs)
    return McpServer(runtime, tools=tools)


def request(method: str, params=None, request_id: int = 1) -> dict:
    message = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        message["params"] = params
    return message


def test_initialize_reports_identity_and_capabilities() -> None:
    server = build_server()
    response = server.handle(request("initialize", {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "unit-test", "version": "1"},
    }))
    result = response["result"]
    assert result["protocolVersion"] == "2025-06-18"
    assert result["serverInfo"]["name"] == "db-doctor-mcp"
    assert result["capabilities"]["tools"]["listChanged"] is False
    assert result["instructions"]
    assert server.initialized


def test_unknown_protocol_version_falls_back_to_the_latest_supported() -> None:
    server = build_server()
    result = server.handle(request("initialize", {"protocolVersion": "1999-01-01"}))["result"]
    assert result["protocolVersion"] == "2025-06-18"


def test_tools_list_matches_the_schema_module() -> None:
    server = build_server()
    result = server.handle(request("tools/list"))["result"]
    assert [tool["name"] for tool in result["tools"]] == schemas.TOOL_NAMES
    for tool in result["tools"]:
        assert tool["inputSchema"]["type"] == "object"
        assert tool["annotations"]["readOnlyHint"] is True


def test_tool_call_returns_text_and_structured_content() -> None:
    server = build_server()
    server.handle(request("initialize", {}))
    result = server.handle(request("tools/call", {
        "name": "diagnose_health", "arguments": {"checks": ["locks"]}}))["result"]
    assert result["isError"] is False
    assert result["content"][0]["type"] == "text"
    assert result["structuredContent"]["tool"] == "diagnose_health"
    assert result["structuredContent"]["arguments"] == {"checks": ["locks"]}


def test_tool_call_error_is_a_result_not_a_protocol_error() -> None:
    def refuse(ctx, args):
        raise GuardrailError("only SELECT is allowed", rule="not_read", hint="Send a SELECT.")

    server = build_server(explain_slow_query=refuse)
    server.handle(request("initialize", {}))
    response = server.handle(request("tools/call", {"name": "explain_slow_query",
                                                    "arguments": {"sql": "delete from t"}}))
    result = response["result"]
    assert result["isError"] is True
    assert result["structuredContent"]["rule"] == "not_read"
    assert "only SELECT is allowed" in result["content"][0]["text"]
    assert "Send a SELECT" in result["content"][0]["text"]


def test_tool_crash_becomes_an_error_result() -> None:
    def explode(ctx, args):
        raise RuntimeError("kaboom")

    server = build_server(analyze_lock_tree=explode)
    server.handle(request("initialize", {}))
    result = server.handle(request("tools/call", {"name": "analyze_lock_tree",
                                                  "arguments": {}}))["result"]
    assert result["isError"] is True
    assert "kaboom" in result["content"][0]["text"]
    # and the server is still answering
    assert server.handle(request("ping", request_id=9))["result"] == {}


def test_unknown_tool_and_unknown_argument_are_invalid_params() -> None:
    server = build_server()
    server.handle(request("initialize", {}))
    unknown_tool = server.handle(request("tools/call", {"name": "drop_everything", "arguments": {}}))
    assert unknown_tool["error"]["code"] == INVALID_PARAMS
    assert "unknown tool" in unknown_tool["error"]["message"]
    unknown_arg = server.handle(request("tools/call", {
        "name": "diagnose_health", "arguments": {"drop": "all"}}))
    assert unknown_arg["error"]["code"] == INVALID_PARAMS


def test_missing_arguments_object_is_invalid_params() -> None:
    server = build_server()
    server.handle(request("initialize", {}))
    response = server.handle(request("tools/call", {"name": "diagnose_health",
                                                    "arguments": ["not", "an", "object"]}))
    assert response["error"]["code"] == INVALID_PARAMS


def test_unknown_method_is_reported() -> None:
    server = build_server()
    assert server.handle(request("resources/nope"))["error"]["code"] == METHOD_NOT_FOUND


def test_empty_capability_lists_are_answered() -> None:
    server = build_server()
    assert server.handle(request("resources/list"))["result"] == {"resources": []}
    assert server.handle(request("prompts/list"))["result"] == {"prompts": []}
    assert server.handle(request("resources/templates/list"))["result"] == {"resourceTemplates": []}


def test_notifications_get_no_response() -> None:
    server = build_server()
    assert server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert server.handle({"jsonrpc": "2.0", "method": "notifications/cancelled",
                          "params": {"requestId": 1}}) is None
    assert server.handle({"jsonrpc": "2.0", "method": "notifications/unknown"}) is None
    assert server.initialized


def test_malformed_envelopes_are_invalid_requests() -> None:
    server = build_server()
    assert server.handle({"id": 1, "method": "ping"})["error"]["code"] == INVALID_REQUEST
    assert server.handle({"jsonrpc": "2.0", "id": 2})["error"]["code"] == INVALID_REQUEST
    assert server.handle([1, 2, 3])["error"]["code"] == INVALID_REQUEST


def test_serve_reads_and_writes_one_json_object_per_line() -> None:
    server = build_server()
    stdin = io.StringIO(
        json.dumps(request("initialize", {})) + "\n"
        + "\n"                                    # blank lines are skipped
        + "{oops}\n"                              # parse error, server survives
        + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n"
        + json.dumps(request("tools/list", request_id=2)) + "\n"
    )
    stdout = io.StringIO()
    assert serve(server, stdin, stdout) == 0
    lines = [line for line in stdout.getvalue().splitlines() if line]
    assert len(lines) == 3
    payloads = [json.loads(line) for line in lines]
    assert payloads[0]["id"] == 1
    assert payloads[1]["error"]["code"] == PARSE_ERROR
    assert payloads[2]["id"] == 2
    for line in lines:
        assert "\n" not in line


def test_response_serialisation_handles_korean_and_decimals() -> None:
    server = build_server(diagnose_health=lambda ctx, args: ToolResult(
        text="정상", structured={"score": 95, "note": "값"}))
    server.handle(request("initialize", {}))
    stdout = io.StringIO()
    serve(server, io.StringIO(json.dumps(request("tools/call", {
        "name": "diagnose_health", "arguments": {}})) + "\n"), stdout)
    payload = json.loads(stdout.getvalue())
    assert payload["result"]["structuredContent"]["note"] == "값"
