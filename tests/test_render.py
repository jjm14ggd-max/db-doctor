"""Renderers: table alignment, Markdown escaping, JSON shape."""

import json

import pytest

from db_doctor import checks as registry
from db_doctor.engine import run
from db_doctor.models import (
    SEVERITY_CRITICAL,
    SEVERITY_NOTICE,
    CheckResult,
    Finding,
    Report,
)
from db_doctor.render import render_report
from db_doctor.render.markdown import render as render_markdown
from db_doctor.render.table import render as render_table
from db_doctor.util import display_width


def _report(results):
    return Report(
        engine="postgres",
        server_version="16.2",
        host="10.0.0.5:5432",
        database="demo",
        user="app",
        started_at="2026-12-11T01:30:00+09:00",
        duration_ms=42.5,
        results=results,
        score=72,
        grade="C",
        tool_version="0.1.0",
    )


def _sample():
    finding = Finding(
        severity=SEVERITY_CRITICAL,
        title="1 blocked session(s)",
        message="1 session waiting on a lock; longest wait 12.0s",
        recommendation="Cancel the root blocker first.",
        columns=(("blocked_pid", "blocked pid"), ("wait_seconds", "waiting (s)")),
        rows=[{"blocked_pid": 30, "wait_seconds": 12.0}, {"blocked_pid": 7, "wait_seconds": 3.5}],
    )
    return _report([CheckResult(key="locks", title="Locks & blocking", status="critical",
                                purpose="Who waits", findings=[finding], metrics={"max_wait_seconds": 12.0})])


def test_table_renders_score_and_sections():
    text = render_table(_sample(), color=False)
    assert "Score 72/100 (C)" in text
    assert "[1/1] Locks & blocking" in text
    assert "CRITICAL" in text
    assert "┌" in text and "┘" in text
    assert "\033[" not in text


def test_table_columns_are_aligned():
    text = render_table(_sample(), color=False)
    lines = [line for line in text.splitlines() if line.strip().startswith(("│", "┌", "├", "└"))]
    assert lines
    widths = {display_width(line) for line in lines}
    assert len(widths) == 1, widths


def test_table_numbers_are_right_aligned():
    text = render_table(_sample(), color=False)
    row = [line for line in text.splitlines() if "12s" in line][0]
    cells = row.split("│")
    assert cells[1].strip() == "30"
    assert cells[1].startswith(" ") and cells[1].endswith(" ")
    assert cells[2].strip() == "12s"


def test_color_can_be_forced():
    text = render_table(_sample(), color=True)
    assert "\033[1;31m" in text


def test_korean_text_keeps_table_aligned():
    finding = Finding(
        severity="notice",
        title="주문 테이블 점검",
        message="인덱스가 사용되지 않았습니다",
        columns=(("table_name", "테이블"), ("index_name", "인덱스")),
        rows=[{"table_name": "주문", "index_name": "idx_주문_상태"}],
    )
    report = _report([CheckResult(key="indexes", title="인덱스 점검", status="notice", findings=[finding])])
    text = render_table(report, color=False)
    lines = [line for line in text.splitlines() if line.strip().startswith(("│", "┌", "├", "└"))]
    assert len({display_width(line) for line in lines}) == 1


def test_markdown_has_summary_and_recommendation():
    text = render_markdown(_sample())
    assert text.startswith("# db-doctor report")
    assert "| # | Check | Status | Findings | Key metric |" in text
    assert "**Recommendation:**" in text
    assert "### CRITICAL · 1 blocked session(s)" in text


def test_markdown_escapes_pipes():
    finding = Finding(
        severity=SEVERITY_NOTICE,
        title="wide table",
        message="a table name contains a pipe",
        columns=(("table_name", "table"),),
        rows=[{"table_name": "weird|name"}],
    )
    text = render_markdown(_report([CheckResult(key="cache", title="Cache", findings=[finding])]))
    assert "weird\\|name" in text


def test_markdown_handles_query_error():
    result = CheckResult(key="locks", title="Locks", status="error", error="permission denied")
    text = render_markdown(_report([result]))
    assert "Query failed: permission denied" in text


def test_json_is_parseable_and_complete():
    payload = json.loads(render_report(_sample(), "json"))
    assert payload["engine"] == "postgres"
    assert payload["score"] == 72
    check = payload["checks"][0]
    assert check["status"] == "critical"
    assert check["findings"][0]["rows"][0]["blocked_pid"] == 30
    assert check["findings"][0]["columns"][0]["label"] == "blocked pid"


def test_html_is_self_contained_and_structured():
    text = render_report(_sample(), "html")
    assert text.startswith("<!DOCTYPE html>")
    assert "<title>db-doctor report — PostgreSQL 16.2 — 10.0.0.5:5432/demo</title>" in text
    assert "<style>" in text and "<script" not in text
    assert "Summary" in text
    assert '<section class="check" id="check-locks">' in text
    assert 'class="pill critical">CRITICAL' in text
    assert "Cancel the root blocker first." in text
    assert 'class="score critical"' in text
    assert "72" in text and "GRADE C" in text
    text.encode("utf-8")  # valid UTF-8, no surrogates


def test_html_escapes_page_content():
    finding = Finding(
        severity="warning",
        title="<script>alert('x')</script>",
        message="a table name has <b>markup</b> & an ampersand",
        columns=(("table_name", "table"),),
        rows=[{"table_name": '<img src=x onerror="boom">'}],
    )
    text = render_report(
        _report([CheckResult(key="indexes", title="Index hygiene", findings=[finding])]), "html"
    )
    assert "<script>alert" not in text
    assert "&lt;script&gt;alert" in text
    assert "&lt;b&gt;markup&lt;/b&gt; &amp; an ampersand" in text
    assert "<img src=x" not in text and "&lt;img" in text


def test_html_marks_numeric_columns_and_errors():
    result = CheckResult(key="cache", title="Buffer cache", status="error", error="permission denied")
    text = render_report(_report([result]), "html")
    assert "Query failed: permission denied" in text
    assert 'class="pill error"' in text
    assert 'class="score ok"' in text


def test_render_report_rejects_unknown_format():
    with pytest.raises(ValueError, match="unknown format"):
        render_report(_sample(), "yaml")


def test_full_report_from_fake_connection(fake_factory):
    conn = fake_factory(
        responses=[("pg_locks", [{"blocked_pid": 9, "blocker_pid": 3, "wait_seconds": 90.0}])]
    )
    report = run(conn, registry.resolve(["locks"]))
    text = render_report(report, "table", color=False)
    assert "CRITICAL" in text
    assert "exit 2" in text
