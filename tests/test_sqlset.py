"""The exported SQL must stay read-only, complete and engine-correct."""

import re

import pytest

from db_doctor import checks as registry
from db_doctor.errors import ConfigError
from db_doctor.models import Context, Thresholds
from db_doctor.sql import placeholders, render
from db_doctor.sqlset import export, statements

WRITE_KEYWORDS = re.compile(
    r"\b(insert|update|delete|drop|alter|truncate|grant|revoke|create|vacuum|analyze|"
    r"reindex|refresh|commit|rollback|set|reset|call|do)\b",
    re.IGNORECASE,
)


def _context(engine):
    return Context(
        engine=engine,
        thresholds=Thresholds(),
        database="demo",
        server_version="16.2" if engine == "postgres" else "8.0.36",
        server_version_num=160002 if engine == "postgres" else 80036,
    )


def _strip_comments(sql):
    lines = []
    for line in sql.splitlines():
        stripped = line.strip()
        if stripped.startswith("--") or not stripped:
            continue
        lines.append(line)
    return "\n".join(lines)


@pytest.mark.parametrize("engine", ["postgres", "mysql"])
def test_every_statement_is_select_only(engine):
    ctx = _context(engine)
    for check in registry.CHECKS:
        for query in check.queries(ctx):
            body = _strip_comments(query.sql).strip()
            assert body.upper().startswith(("SELECT", "WITH")), f"{check.key}/{query.key}: {body[:60]}"
            match = WRITE_KEYWORDS.search(body)
            assert match is None, (
                f"{check.key}/{query.key} contains a write keyword {match.group(0)!r}"
            )


@pytest.mark.parametrize("engine", ["postgres", "mysql"])
def test_every_template_placeholder_resolves(engine):
    ctx = _context(engine)
    for check in registry.CHECKS:
        for query in check.queries(ctx):
            assert "%(" not in query.sql, f"{check.key}/{query.key} has an unfilled placeholder"


def test_render_rejects_stray_percent():
    ctx = _context("postgres")
    with pytest.raises(ConfigError, match="bare"):
        render("SELECT 1 WHERE name LIKE 'a%'", ctx)


def test_render_substitutes_thresholds():
    ctx = _context("postgres")
    sql = render("SELECT 1 WHERE age > %(long_query_seconds)s LIMIT %(top_n)s", ctx)
    assert "age > 60" in sql
    assert "LIMIT 10" in sql


def test_placeholders_lists_names():
    assert placeholders("SELECT %(a)s, %(b)s") == ["a", "b"]


def test_export_contains_every_check_header():
    ctx = _context("postgres")
    text = export(registry.CHECKS, ctx, "2026-12-11T01:00:00+09:00")
    for check in registry.CHECKS:
        assert check.title.upper() in text
    assert "db-doctor" in text
    assert text.endswith("\n")
    assert "read-only SELECT" in text


def test_export_bakes_thresholds_into_sql():
    ctx = _context("postgres")
    ctx.thresholds.lock_wait_seconds = 2.5
    text = export([registry.BY_KEY["locks"]], ctx, "now")
    assert "2.5" in text


def test_mysql_export_is_mysql_flavoured():
    ctx = _context("mysql")
    text = export(registry.CHECKS, ctx, "now")
    assert "performance_schema" in text
    assert "pg_stat_activity" not in text


def test_postgres_export_is_postgres_flavoured():
    ctx = _context("postgres")
    text = export(registry.CHECKS, ctx, "now")
    assert "pg_stat_activity" in text
    assert "performance_schema" not in text


def test_statements_are_complete():
    ctx = _context("postgres")
    all_sql = statements(registry.CHECKS, ctx)
    assert len(all_sql) == 12  # locks 1, xact 1, indexes 4, bloat 1, cache 4, seqscan 1
    for sql in all_sql:
        assert sql.strip()
