"""Report renderers: terminal table, Markdown, JSON and standalone HTML."""

from __future__ import annotations

from typing import Optional

from db_doctor.models import Report

FORMATS = ("table", "markdown", "json", "html")


def render_report(report: Report, fmt: str = "table", color: Optional[bool] = None) -> str:
    if fmt == "table":
        from db_doctor.render.table import render

        return render(report, color=color)
    if fmt in ("markdown", "md"):
        from db_doctor.render.markdown import render

        return render(report)
    if fmt == "json":
        from db_doctor.render.json_out import render

        return render(report)
    if fmt in ("html", "htm"):
        from db_doctor.render.html_out import render

        return render(report)
    raise ValueError(f"unknown format {fmt!r}; expected one of {', '.join(FORMATS)}")
