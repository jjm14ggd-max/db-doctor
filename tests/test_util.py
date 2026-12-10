"""Formatting helpers, including East Asian width handling."""

import datetime as dt
from decimal import Decimal

from db_doctor.util import (
    display_width,
    fit,
    fmt_bytes,
    fmt_duration,
    fmt_number,
    normalize_row,
    normalize_value,
    single_line,
)


def test_normalize_decimal_to_float():
    assert normalize_value(Decimal("12.50")) == 12.5


def test_normalize_datetime_to_isoformat():
    moment = dt.datetime(2026, 12, 11, 1, 30, tzinfo=dt.timezone(dt.timedelta(hours=9)))
    assert normalize_value(moment) == "2026-12-11T01:30:00+09:00"


def test_normalize_timedelta_to_seconds():
    assert normalize_value(dt.timedelta(minutes=2, seconds=3)) == 123.0


def test_normalize_bytes_to_hex():
    assert normalize_value(b"\x00\xff") == "00ff"


def test_normalize_nested_and_row():
    payload = {"a": Decimal("1.5"), "b": [dt.date(2026, 1, 2)]}
    assert normalize_row(payload) == {"a": 1.5, "b": ["2026-01-02"]}


def test_normalize_non_finite_float_is_text():
    assert normalize_value(float("nan")) == "nan"


def test_fmt_bytes():
    assert fmt_bytes(0) == "0 B"
    assert fmt_bytes(1536) == "1.5 KB"
    assert fmt_bytes(1024 ** 3 * 2.5) == "2.5 GB"


def test_fmt_duration():
    assert fmt_duration(3.44) == "3.4s"
    assert fmt_duration(92) == "1m32s"
    assert fmt_duration(7300) == "2.0h"
    assert fmt_duration(259200) == "3.0d"
    assert fmt_duration(-1) == "-"


def test_fmt_number():
    assert fmt_number(1234567) == "1,234,567"
    assert fmt_number(12.345, 1) == "12.3"


def test_display_width_counts_korean_as_two():
    assert display_width("orders") == 6
    assert display_width("주문") == 4
    assert display_width("a주") == 3


def test_fit_pads_and_truncates():
    assert fit("ab", 4) == "ab  "
    assert fit("ab", 4, align="right") == "  ab"
    assert fit("abcdef", 4) == "abc…"
    assert display_width(fit("주문주문주문", 5)) == 5


def test_single_line_collapses_whitespace():
    assert single_line("SELECT\n  1   AS x") == "SELECT 1 AS x"
    assert single_line("x" * 10, limit=5) == "xxxx…"
