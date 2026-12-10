"""Terminal renderer: box-drawing tables sized for the actual content."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

from db_doctor.models import Report
from db_doctor.render.format import (
    count_phrase,
    engine_label,
    format_timestamp,
    format_value,
    key_metric,
    status_label,
    style,
    use_color,
    wrap,
)
from db_doctor.util import display_width, fit, fmt_duration, fmt_number

TOTAL_WIDTH = 110
MAX_CELL_WIDTH = 46
NUMERIC_HINTS = ("_bytes", "_seconds", "_pct", "_pid", "_scans", "_scan", "_rows", "_size")


def render(report: Report, color: Optional[bool] = None, width: int = TOTAL_WIDTH) -> str:
    paint = use_color(color)
    lines: List[str] = []
    lines.extend(_header(report, paint))
    for index, result in enumerate(report.results, start=1):
        lines.append("")
        lines.extend(_section_title(index, len(report.results), result, paint, width))
        if result.error:
            for line in wrap(f"query failed: {result.error}", width - 4):
                lines.append(style("    " + line, "error", paint))
        if not result.findings and not result.error:
            detail = key_metric(result) or "no findings"
            lines.append(style(f"    {detail}", "ok", paint))
        for finding in result.findings:
            lines.append("")
            lines.append(_severity_line(finding, paint))
            for line in wrap(finding.message, width - 4):
                lines.append("    " + line)
            if finding.columns and finding.rows:
                lines.extend(_table(finding.columns, finding.rows, paint))
            if finding.recommendation:
                wrapped = wrap(finding.recommendation, width - 8)
                for position, line in enumerate(wrapped):
                    prefix = "    -> " if position == 0 else "       "
                    lines.append(style(prefix + line, "muted", paint))
    lines.append("")
    return "\n".join(lines)


def _header(report: Report, paint: bool) -> List[str]:
    title = f"db-doctor {report.tool_version}"
    server = f"{engine_label(report.engine)} {report.server_version}".strip()
    target = f"{report.host}/{report.database}" if report.host else report.database
    first = f"{style(title, 'bold', paint)}  {server}  {target}"
    if report.user:
        first += f"  (as {report.user})"
    second = (
        f"{format_timestamp(report.started_at)}  |  "
        f"{len(report.results)} checks in {fmt_duration(report.duration_ms / 1000)}  |  "
        f"{'read-only session' if report.read_only else 'session'}  |  exit {_exit(report)}"
    )
    counts = count_phrase(report.counts)
    score_color = "ok" if report.score >= 90 else ("warning" if report.score >= 65 else "critical")
    third = (style(f"Score {report.score}/100 ({report.grade})", score_color, paint)
             + f"  |  {counts}")
    return [first, second, third, "-" * TOTAL_WIDTH]


def _exit(report: Report) -> int:
    from db_doctor.engine import overall_exit_code

    return overall_exit_code(report)


def _section_title(index: int, total: int, result, paint: bool, width: int) -> List[str]:
    label = f"[{index}/{total}] {result.title}"
    status = status_label("error" if result.error else result.status)
    right = status if result.error else f"{status}  {fmt_number(len(result.findings))} finding(s)"
    right_width = display_width(right)
    dash_width = max(2, width - display_width(label) - right_width - 4)
    line = f"{style(label, 'bold', paint)} {'.' * dash_width} "
    return [line + style(right, _status_kind(result), paint)]


def _status_kind(result) -> str:
    if result.error:
        return "error"
    return result.status if result.status in ("critical", "warning", "notice", "ok", "skipped") else "ok"


def _severity_line(finding, paint: bool) -> str:
    tag = status_label(finding.severity)
    heading = style(f"  {tag}", finding.severity, paint)
    return f"{heading}  {style(finding.title, 'bold', paint)}"


def _table(columns: Sequence[tuple], rows: Sequence[Dict[str, Any]], paint: bool) -> List[str]:
    headers = [label for _, label in columns]
    cells: List[List[str]] = []
    for row in rows:
        cells.append([format_value(key, row.get(key)) for key, _ in columns])

    widths: List[int] = []
    numeric: List[bool] = []
    for position, (key, _) in enumerate(columns):
        content = [headers[position]] + [line[position] for line in cells]
        widest = max(display_width(value) for value in content)
        widths.append(min(widest, MAX_CELL_WIDTH))
        numeric.append(all(_is_numeric(line[position]) for line in cells) and bool(cells)
                        and key.endswith(NUMERIC_HINTS))

    out: List[str] = []
    border = _border(widths, "top")
    out.append("    " + border)
    out.append("    " + _row(headers, widths, numeric, header=True))
    out.append("    " + _border(widths, "mid"))
    for line in cells:
        out.append("    " + _row(line, widths, numeric))
    out.append("    " + _border(widths, "bottom"))
    truncated = len(rows)
    if truncated:
        out.append(style(f"    ({truncated} row(s) shown)", "muted", paint))
    return out


def _is_numeric(text: str) -> bool:
    if text in ("-", ""):
        return True
    cleaned = text.replace(",", "").replace("%", "").replace("+", "")
    for suffix in ("s", "m", "h", "d", "B", "KB", "MB", "GB", "TB"):
        if cleaned.endswith(suffix):
            cleaned = cleaned[: -len(suffix)]
    try:
        float(cleaned.strip())
        return True
    except ValueError:
        return False


def _border(widths: Sequence[int], kind: str) -> str:
    left, mid, right = {"top": ("┌", "┬", "┐"), "mid": ("├", "┼", "┤"),
                        "bottom": ("└", "┴", "┘")}[kind]
    return left + mid.join("─" * (width + 2) for width in widths) + right


def _row(values: Sequence[str], widths: Sequence[int], numeric: Sequence[bool],
         header: bool = False) -> str:
    parts = []
    for value, width, is_number in zip(values, widths, numeric):
        align = "right" if is_number and not header else "left"
        parts.append(" " + fit(value, width, align) + " ")
    return "│" + "│".join(parts) + "│"
