"""The four MCP tools, wired to the checks that already exist in the CLI.

Each function takes the injected :class:`ToolContext` and the parsed arguments
and returns a :class:`ToolResult`: Markdown for the model to read and a
structured dict for a program. The tools deliberately share the CLI's engine and
checks, so a report produced through MCP and one produced by ``db-doctor`` on the
command line cannot drift apart.

Nothing here writes. ``explain_slow_query`` is the only tool that accepts SQL
from the caller, and its statement passes :func:`db_doctor.guard.ensure_read_only_sql`
before a connection is opened.
"""

from __future__ import annotations

import contextlib
import dataclasses
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence

from db_doctor import checks as registry
from db_doctor import engine as runner
from db_doctor.dsn import Dsn
from db_doctor.errors import ConfigError
from db_doctor.guard import ensure_read_only_sql
from db_doctor.models import CheckResult, Report, Thresholds
from db_doctor.pii import mask_obj, mask_text
from db_doctor.profiles import Resolution, resolve
from db_doctor.render import render_report


@dataclass
class Runtime:
    """Server-wide configuration plus the seams tests replace."""

    default_target: Optional[str] = None
    engine: Optional[str] = None
    profiles_file: Optional[str] = None
    statement_timeout: float = 15.0
    connect_timeout: float = 10.0
    max_rows: int = 25
    pin_target: bool = False
    thresholds: Thresholds = field(default_factory=Thresholds)
    connection_factory: Optional[Callable[..., Any]] = None
    resolver: Callable[..., Resolution] = resolve

    def resolve(self, target: Optional[str]) -> Resolution:
        if self.pin_target and target:
            raise ConfigError(
                "dsn_or_profile is disabled on this server (--pin-target): every tool call uses "
                "the target the server was started with"
            )
        return self.resolver(
            target,
            engine=self.engine,
            default=self.default_target,
            profiles_file=self.profiles_file,
        )

    def timeouts(self, resolution: Resolution) -> Dict[str, float]:
        return {
            "statement_timeout_s": float(resolution.statement_timeout or self.statement_timeout),
            "connect_timeout_s": float(resolution.connect_timeout or self.connect_timeout),
        }

    @contextlib.contextmanager
    def session(self, target: Optional[str] = None) -> Iterator[tuple]:
        """Open one read-only session and always close it."""
        resolution = self.resolve(target)
        factory = self.connection_factory or _connect

        connection = factory(resolution.dsn, **self.timeouts(resolution))
        try:
            _ensure_supported(connection)
            yield connection, resolution
        finally:
            try:
                connection.close()
            except Exception:  # noqa: BLE001 - closing must never mask the real error
                pass


def _connect(dsn: Dsn, **kwargs: Any) -> Any:
    from db_doctor.drivers import connect

    return connect(dsn, **kwargs)


def _ensure_supported(connection: Any) -> None:
    """MySQL 5.7 has no performance_schema.data_lock_waits: say so up front."""
    info = getattr(connection, "info", {}) or {}
    if str(getattr(connection, "engine", info.get("engine", ""))) != "mysql":
        return
    version = str(info.get("server_version") or "")
    digits = "".join(ch for ch in version.split(".")[0] if ch.isdigit())
    if digits and int(digits) < 8:
        raise ConfigError(
            f"MySQL {version} is not supported: the lock tools need "
            "performance_schema.data_lock_waits (MySQL 8.0+)"
        )


# --------------------------------------------------------------------- helpers
def _as_list(value: Any, name: str) -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        if not text or text.lower() == "all":
            return []
        return [part.strip() for part in text.split(",") if part.strip()]
    if isinstance(value, (list, tuple)):
        items: List[str] = []
        for item in value:
            if not isinstance(item, str):
                raise ConfigError(f"{name} must be a list of strings")
            if item.strip():
                items.extend(part.strip() for part in item.split(",") if part.strip())
        return [] if any(item.lower() == "all" for item in items) else items
    raise ConfigError(f"{name} must be a list of strings or a comma separated string")


def _int(value: Any, default: int, low: int, high: int) -> int:
    if value is None:
        return default
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"expected an integer, got {value!r}") from exc
    return max(low, min(high, number))


def _bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _thresholds(runtime: Runtime, top: Optional[int] = None) -> Thresholds:
    if top is None:
        return dataclasses.replace(runtime.thresholds)
    return dataclasses.replace(runtime.thresholds, top_n=_int(top, runtime.thresholds.top_n, 1, 50))


def _report_text(report: Report) -> str:
    return mask_text(render_report(report, "markdown"))


def _limit_rows(rows: Sequence[dict], limit: int) -> List[dict]:
    return [dict(row) for row in list(rows)[: max(0, limit)]]


def _check_summary(result: CheckResult) -> Dict[str, Any]:
    return {
        "check": result.key,
        "status": "error" if result.error else result.status,
        "severity": result.severity,
        "findings": len(result.findings),
        "duration_ms": round(result.duration_ms, 1),
        "error": mask_text(result.error) if result.error else None,
    }


# ----------------------------------------------------------------------- tools
def diagnose_health(ctx: Any, args: Dict[str, Any]) -> Any:
    from db_doctor.mcp.protocol import ToolResult

    runtime: Runtime = ctx.runtime
    selected = registry.resolve(_as_list(args.get("checks"), "checks"))
    thresholds = _thresholds(runtime, args.get("top"))

    with runtime.session(args.get("dsn_or_profile")) as (connection, resolution):
        report = runner.run(connection, selected, thresholds)

    structured = mask_obj(report.as_dict())
    structured.update({
        "target": resolution.label(),
        "target_source": resolution.source,
        "exit_code": runner.overall_exit_code(report),
        "checks": [_check_summary(result) for result in report.results],
        "statement_timeout_seconds": runtime.timeouts(resolution)["statement_timeout_s"],
        "masking": "personal identifiers and secret-named columns are replaced with ***",
    })
    return ToolResult(text=_report_text(report), structured=structured)


def explain_slow_query(ctx: Any, args: Dict[str, Any]) -> Any:
    from db_doctor.mcp import plan

    runtime: Runtime = ctx.runtime
    sql = args.get("sql")
    include_plan = _bool(args.get("include_plan"), True)
    # Refuse the statement before a connection is opened: an agent must not be able
    # to make the server dial out for SQL the guardrails would reject anyway.
    statement = ensure_read_only_sql(sql)

    with runtime.session(args.get("dsn_or_profile")) as (connection, resolution):
        result = plan.explain(connection, statement, include_plan=include_plan,
                              max_rows=runtime.max_rows)

    result["target"] = resolution.label()
    result["target_source"] = resolution.source
    result["statement_timeout_seconds"] = runtime.timeouts(resolution)["statement_timeout_s"]
    result["markdown"] = plan.render_markdown(result)
    text = result.pop("markdown", "")
    structured = mask_obj(result)
    return _tool_result(structured, text)


def analyze_lock_tree(ctx: Any, args: Dict[str, Any]) -> Any:
    from db_doctor.mcp import locks

    runtime: Runtime = ctx.runtime
    include_idle = _bool(args.get("include_idle_in_transaction"), True)

    with runtime.session(args.get("dsn_or_profile")) as (connection, resolution):
        result = locks.analyze(connection, include_idle=include_idle,
                               max_rows=runtime.max_rows,
                               thresholds=runtime.thresholds)

    result["target"] = resolution.label()
    result["target_source"] = resolution.source
    text = locks.render_markdown(result)
    structured = mask_obj(result)
    return _tool_result(structured, text)


def generate_rca_draft(ctx: Any, args: Dict[str, Any]) -> Any:
    from db_doctor.mcp import rca

    runtime: Runtime = ctx.runtime
    symptoms = _as_list(args.get("symptoms"), "symptoms")
    if not symptoms:
        raise ConfigError("symptoms is required: describe what was observed, one item per symptom")
    window = str(args.get("incident_window") or "").strip() or "last 60 minutes"
    service = str(args.get("service") or "").strip()

    with runtime.session(args.get("dsn_or_profile")) as (connection, resolution):
        result = rca.build(connection, symptoms=symptoms, window=window, service=service,
                           thresholds=runtime.thresholds, max_rows=runtime.max_rows)

    result["target"] = resolution.label()
    result["target_source"] = resolution.source
    text = result.pop("markdown", "")
    structured = mask_obj(result)
    return _tool_result(structured, text)


def _tool_result(structured: Dict[str, Any], text: str) -> Any:
    from db_doctor.mcp.protocol import ToolResult

    return ToolResult(text=mask_text(str(text or "")), structured=structured)


TOOLS: Dict[str, Callable[[Any, Dict[str, Any]], Any]] = {
    "diagnose_health": diagnose_health,
    "explain_slow_query": explain_slow_query,
    "analyze_lock_tree": analyze_lock_tree,
    "generate_rca_draft": generate_rca_draft,
}

__all__ = ["Runtime", "TOOLS", "diagnose_health", "explain_slow_query",
           "analyze_lock_tree", "generate_rca_draft"]
