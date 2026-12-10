"""The paste-ready SQL bundle behind --export-sql / --dry-run."""

from __future__ import annotations

from typing import Iterable, List

from db_doctor import __version__
from db_doctor.models import Context

RULE = "-- " + "-" * 76
ENGINE_LABELS = {"postgres": "PostgreSQL", "mysql": "MySQL"}


def export(checks: Iterable, ctx: Context, generated_at: str) -> str:
    """Render every selected check's SQL with its thresholds baked in."""
    lines: List[str] = []
    engine_label = ENGINE_LABELS.get(ctx.engine, ctx.engine)
    lines.append(RULE)
    lines.append(f"-- db-doctor {__version__} - {engine_label} diagnostic SQL bundle")
    lines.append(f"-- generated {generated_at}")
    lines.append("--")
    lines.append("-- Every statement below is a single read-only SELECT. Run them in order")
    lines.append("-- during an incident, or paste the one you need into a console.")
    lines.append("-- Thresholds are baked into the WHERE clauses:")
    for key, value in ctx.thresholds.as_dict().items():
        lines.append(f"--   {key} = {value}")
    lines.append(RULE)
    lines.append("")

    for index, check in enumerate(checks, start=1):
        lines.append("-- =========================================================================")
        lines.append(f"-- {index}. {check.title.upper()}  [{check.key}]")
        lines.append(f"--    {check.purpose}")
        lines.append("-- =========================================================================")
        for query in check.queries(ctx):
            lines.append("")
            lines.append(f"-- ({query.key}) {query.purpose}")
            sql = query.sql.strip()
            if not sql.endswith(";"):
                sql += ";"
            lines.append(sql)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def statements(checks: Iterable, ctx: Context) -> List[str]:
    """All SQL statements, used by tests to assert the bundle stays read-only."""
    collected: List[str] = []
    for check in checks:
        for query in check.queries(ctx):
            collected.append(query.sql)
    return collected
