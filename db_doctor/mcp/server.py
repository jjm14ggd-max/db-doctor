"""``db-doctor-mcp``: start the read-only diagnostic MCP server on stdio.

    db-doctor-mcp --dsn postgresql://app@db:5432/orders
    db-doctor-mcp --profiles ~/.config/db-doctor/profiles.json   # tools pass profile names
    db-doctor-mcp --dsn "$DSN" --pin-target                      # tools may not choose a target

stdout is the protocol channel: nothing is ever printed there except JSON-RPC
frames. Logs go to stderr (Claude Desktop keeps them in its own log file;
``--log-level DEBUG`` shows every tool call).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from typing import List, Optional, Sequence

from db_doctor import __version__
from db_doctor.guard import describe_rules
from db_doctor.mcp import schemas
from db_doctor.mcp.protocol import (
    LATEST_PROTOCOL_VERSION,
    SERVER_NAME,
    SUPPORTED_PROTOCOL_VERSIONS,
    McpServer,
    redirect_stdout_guard,
    serve,
)
from db_doctor.mcp.tools import Runtime

ENV_DSN = "DB_DOCTOR_DSN"

LOG_FORMAT = "%(asctime)s %(name)s %(levelname)s %(message)s"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="db-doctor-mcp",
        description="Read-only PostgreSQL/MySQL diagnostics for AI agents, over the Model "
                    "Context Protocol (stdio).",
        epilog=(
            "tools:\n  " + "\n  ".join(f"{tool['name']:<20} {tool['title']}" for tool in schemas.TOOLS)
            + "\n\nsafety:\n  " + "\n  ".join(describe_rules())
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"{SERVER_NAME} {__version__}")
    parser.add_argument("--dsn", help=f"default target for tool calls (or set ${ENV_DSN})")
    parser.add_argument("--engine", help="postgres | mysql, when the DSN has no scheme")
    parser.add_argument("--profiles", metavar="PATH",
                        help="profiles.json holding named connection strings")
    parser.add_argument("--pin-target", action="store_true",
                        help="ignore dsn_or_profile from tools: every call uses --dsn")
    parser.add_argument("--statement-timeout", type=float, default=15.0, metavar="SECONDS",
                        help="per-statement cap (default: 15)")
    parser.add_argument("--connect-timeout", type=float, default=10.0, metavar="SECONDS")
    parser.add_argument("--max-rows", type=int, default=25, metavar="N",
                        help="rows per result table (default: 25)")
    parser.add_argument("--log-level", default="INFO",
                        choices=("DEBUG", "INFO", "WARNING", "ERROR"), help="stderr log level")
    parser.add_argument("--print-config", action="store_true",
                        help="print an MCP client configuration snippet for this command and exit")
    parser.add_argument("--list-tools", action="store_true", help="print the tools/list JSON and exit")
    parser.add_argument("--list-rules", action="store_true", help="print the SQL guardrails and exit")
    return parser


def _client_snippet(argv: Sequence[str]) -> str:
    command = "db-doctor-mcp"
    args = [arg for arg in argv if arg not in ("--print-config",)]
    config = {
        "mcpServers": {
            "db-doctor": {
                "command": command,
                "args": args,
            }
        }
    }
    return json.dumps(config, indent=2, ensure_ascii=False)


def main(argv: Optional[Sequence[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    args = build_parser().parse_args(argv)

    logging.basicConfig(stream=sys.stderr, level=getattr(logging, args.log_level),
                        format=LOG_FORMAT)
    logging.getLogger("db_doctor.mcp").setLevel(getattr(logging, args.log_level))

    if args.list_tools:
        print(json.dumps({"tools": schemas.TOOLS}, indent=2, ensure_ascii=False))
        return 0
    if args.list_rules:
        print("protocol versions: " + ", ".join(SUPPORTED_PROTOCOL_VERSIONS)
              + f" (latest {LATEST_PROTOCOL_VERSION})")
        for rule in describe_rules():
            print(f"- {rule}")
        return 0
    if args.print_config:
        print(_client_snippet(argv))
        return 0

    runtime = Runtime(
        default_target=args.dsn or os.environ.get(ENV_DSN),
        engine=args.engine,
        profiles_file=args.profiles,
        statement_timeout=max(1.0, args.statement_timeout),
        connect_timeout=max(1.0, args.connect_timeout),
        max_rows=max(1, min(200, args.max_rows)),
        pin_target=args.pin_target,
    )
    server = McpServer(runtime, name=SERVER_NAME, version=__version__)

    # From here on, fd 1 belongs to JSON-RPC and every stray print lands on stderr.
    protocol_stdout = redirect_stdout_guard()
    try:
        return serve(server, sys.stdin, protocol_stdout)
    except KeyboardInterrupt:  # pragma: no cover - interactive stop
        return 130
    except BrokenPipeError:  # pragma: no cover - client went away
        return 0


def _spawn_hint(runtime: Runtime) -> List[str]:  # pragma: no cover - documentation helper
    return [SERVER_NAME, "--dsn", runtime.default_target or "$" + ENV_DSN]


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
