"""Shared formatting for the table and Markdown renderers."""

from __future__ import annotations

import datetime as _dt
import os
from typing import Any, List, Optional, Sequence

from db_doctor.models import (
    SEVERITY_CRITICAL,
    SEVERITY_NOTICE,
    SEVERITY_WARNING,
    CheckResult,
)
from db_doctor.util import (
    as_float,
    display_width,
    fmt_bytes,
    fmt_duration,
    fmt_number,
    single_line,
)

ANSI = {
    "critical": "\033[1;31m",
    "warning": "\033[33m",
    "notice": "\033[36m",
    "ok": "\033[32m",
    "error": "\033[35m",
    "skipped": "\033[2m",
    "muted": "\033[2m",
    "bold": "\033[1m",
    "reset": "\033[0m",
}

STATUS_LABEL = {
    "critical": "CRITICAL",
    "warning": "WARNING",
    "notice": "NOTICE",
    "ok": "OK",
    "error": "ERROR",
    "skipped": "SKIPPED",
}

#: metric key -> (label, kind) shown in the one-line summary per check
KEY_METRIC = {
    "locks": ("max_wait_seconds", "duration", "longest wait"),
    "transactions": ("sessions", "count", "open/long sessions"),
    "indexes": ("unused_count", "count", "unused indexes"),
    "bloat": ("max_bloat_pct", "percent", "max bloat"),
    "cache": ("cache_hit_pct", "percent", "cache hit"),
    "seqscan": ("flagged", "count", "hotspot tables"),
}


def use_color(explicit: Optional[bool]) -> bool:
    if explicit is not None:
        return explicit
    if os.environ.get("NO_COLOR"):
        return False
    try:
        return bool(os.isatty(1))
    except (AttributeError, ValueError):  # pragma: no cover
        return False


def style(text: str, kind: str, color: bool) -> str:
    if not color:
        return text
    code = ANSI.get(kind)
    return f"{code}{text}{ANSI['reset']}" if code else text


def status_label(status: str) -> str:
    return STATUS_LABEL.get(status, status.upper())


ENGINE_LABEL = {"postgres": "PostgreSQL", "mysql": "MySQL"}


def engine_label(engine: str) -> str:
    return ENGINE_LABEL.get(engine, engine.capitalize())


def format_timestamp(iso: str) -> str:
    try:
        moment = _dt.datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return str(iso)
    base = moment.strftime("%Y-%m-%d %H:%M:%S")
    offset = moment.strftime("%z")
    if offset:
        base += f" {offset[:3]}:{offset[3:]}"
    return base


def format_value(key: str, value: Any) -> str:
    if value is None or value == "":
        return "-"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, (int, float)):
        number = as_float(value)
        if key.endswith("_bytes"):
            return fmt_bytes(number)
        if key.endswith("_seconds"):
            return fmt_duration(number)
        if key.endswith("_pct"):
            return f"{number:.1f}"
        if isinstance(value, float) and not float(value).is_integer():
            return f"{number:,.1f}"
        if abs(number) >= 10000:
            return fmt_number(number)
        return f"{number:,.0f}" if abs(number) >= 1000 else f"{number:g}"
    return single_line(str(value))


def key_metric(result: CheckResult) -> str:
    spec = KEY_METRIC.get(result.key)
    if not spec:
        return ""
    metric, kind, label = spec
    raw = result.metrics.get(metric)
    if raw is None:
        return ""
    number = as_float(raw)
    if kind == "duration":
        return f"{label} {fmt_duration(number)}"
    if kind == "percent":
        return f"{label} {number:.1f}%"
    return f"{label} {fmt_number(number)}"


def wrap(text: str, width: int) -> List[str]:
    """Wrap on spaces, counting CJK characters as two columns."""
    if not text:
        return [""]
    words = str(text).split()
    lines: List[str] = []
    current = ""
    for word in words:
        candidate = f"{current} {word}".strip()
        if display_width(candidate) <= width or not current:
            current = candidate
        else:
            lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines or [""]


def count_phrase(report_counts: dict) -> str:
    parts = []
    for severity, label in ((SEVERITY_CRITICAL, "critical"), (SEVERITY_WARNING, "warning"),
                            (SEVERITY_NOTICE, "notice")):
        count = report_counts.get(severity, 0)
        if count:
            parts.append(f"{count} {label}")
    return ", ".join(parts) if parts else "no findings"


def join_columns(columns: Sequence[tuple], prefix: str = "") -> str:
    return prefix + ", ".join(label for _, label in columns)
