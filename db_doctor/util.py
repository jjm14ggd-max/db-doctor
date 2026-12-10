"""Small helpers shared by the drivers, checks and renderers."""

from __future__ import annotations

import datetime as _dt
import unicodedata
from decimal import Decimal
from typing import Any, Iterable, Mapping

_UNIT_STEPS = (
    ("B", 1),
    ("KB", 1024),
    ("MB", 1024 ** 2),
    ("GB", 1024 ** 3),
    ("TB", 1024 ** 4),
    ("PB", 1024 ** 5),
)


def normalize_value(value: Any) -> Any:
    """Convert a driver value into something JSON- and table-safe.

    Drivers hand back Decimals, datetimes, timedeltas, memoryviews and lists.
    Everything downstream (checks, renderers, JSON) expects primitives, so the
    conversion happens once, at the driver boundary.
    """
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        # NaN/Infinity are not valid JSON; keep them as text.
        if value != value or value in (float("inf"), float("-inf")):
            return str(value)
        return value
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (_dt.datetime, _dt.date, _dt.time)):
        return value.isoformat()
    if isinstance(value, _dt.timedelta):
        return value.total_seconds()
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    if isinstance(value, Mapping):
        return {str(k): normalize_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [normalize_value(v) for v in value]
    return str(value)


def normalize_row(row: Mapping[str, Any]) -> dict:
    return {str(k): normalize_value(v) for k, v in row.items()}


def normalize_rows(rows: Iterable[Mapping[str, Any]]) -> list:
    return [normalize_row(r) for r in rows]


def as_float(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def as_int(value: Any, default: int = 0) -> int:
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def fmt_number(value: Any, digits: int = 0) -> str:
    """1234567 -> '1,234,567'; 12.345 -> '12.3' with digits=1."""
    if value is None:
        return "-"
    number = as_float(value)
    if digits <= 0:
        return f"{int(round(number)):,}"
    text = f"{number:,.{digits}f}"
    return text


def fmt_bytes(value: Any) -> str:
    if value is None:
        return "-"
    size = as_float(value)
    sign = "-" if size < 0 else ""
    size = abs(size)
    for unit, step in _UNIT_STEPS:
        if size < step * 1024 or unit == "PB":
            if unit == "B":
                return f"{sign}{int(size)} B"
            scaled = size / step
            return f"{sign}{scaled:.1f} {unit}" if scaled < 10 else f"{sign}{scaled:.0f} {unit}"
    return f"{sign}{size:.0f} B"


def fmt_duration(seconds: Any) -> str:
    """3.4 -> '3.4s', 92 -> '1m32s', 7300 -> '2.0h', 259200 -> '3.0d'."""
    if seconds is None:
        return "-"
    total = as_float(seconds)
    if total < 0:
        return "-"
    if total < 60:
        return f"{total:.1f}s" if total < 10 else f"{total:.0f}s"
    if total < 3600:
        minutes, secs = divmod(int(round(total)), 60)
        return f"{minutes}m{secs:02d}s"
    if total < 86400:
        return f"{total / 3600:.1f}h"
    return f"{total / 86400:.1f}d"


def plural(count: Any, singular: str, plural_form: str | None = None) -> str:
    """2, 'index' -> '2 indexes'; 1, 'index' -> '1 index'."""
    number = as_int(count)
    word = singular if number == 1 else (plural_form or f"{singular}s")
    return f"{number:,} {word}"


def fmt_age(seconds: Any) -> str:
    """Spelled-out age for prose: '30 days', '6 hours', '12 minutes'."""
    total = as_float(seconds)

    def unit(value: float, name: str) -> str:
        count = int(round(value))
        return f"{count} {name}" if count == 1 else f"{count} {name}s"

    if total >= 86400:
        return unit(total / 86400, "day")
    if total >= 3600:
        return unit(total / 3600, "hour")
    if total >= 60:
        return unit(total / 60, "minute")
    return unit(total, "second")


def display_width(text: str) -> int:
    """Terminal column width, counting CJK characters as two columns."""
    width = 0
    for char in text:
        if unicodedata.combining(char):
            continue
        width += 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
    return width


def fit(text: str, width: int, align: str = "left") -> str:
    """Pad or truncate text to exactly `width` terminal columns."""
    text = "" if text is None else str(text)
    if display_width(text) > width:
        if width <= 1:
            return "…"[:width]
        out, used = [], 0
        for char in text:
            char_width = 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
            if used + char_width > width - 1:
                break
            out.append(char)
            used += char_width
        text = "".join(out) + "…"
        used += 1
    else:
        used = display_width(text)
    pad = " " * max(0, width - used)
    return pad + text if align == "right" else text + pad


def single_line(text: Any, limit: int | None = None) -> str:
    """Collapse a multi-line SQL statement into one readable line."""
    if text is None:
        return ""
    collapsed = " ".join(str(text).split())
    if limit and len(collapsed) > limit:
        return collapsed[: limit - 1] + "…"
    return collapsed
