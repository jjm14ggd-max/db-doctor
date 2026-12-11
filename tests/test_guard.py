"""The SQL guardrails: what an agent may hand to explain_slow_query."""

from __future__ import annotations

import pytest

from db_doctor.errors import GuardrailError
from db_doctor.guard import (
    allowed_statement,
    blank_literals,
    ensure_read_only_sql,
    split_statements,
    strip_comments,
    unquoted_words,
)


@pytest.mark.parametrize("sql", [
    "select 1",
    "SELECT * FROM orders WHERE id = 1",
    "  select 1  ",
    "SELECT 1;",
    "with recent as (select * from orders where created_at > now() - interval '1 day')\n"
    "select count(*) from recent",
    "values (1), (2)",
    "table orders",
    "select 'delete from orders' as note",
    "select 1 /* delete from orders */",
    "select 1 -- delete from orders\n",
    "select * from t where query like '%pg_sleep%'",
    "select * from t where note = 'it''s fine; really'",
    "select $$ drop table t $$ as literal",
    "select $tag$ delete $tag$ as literal",
    "select count(*) from generate_series(1, 10)",
    "SELECT * FROM t WHERE x = 1 AND y = 2 ORDER BY x LIMIT 10",
    "select coalesce(a, b) from t",
])
def test_reads_are_allowed(sql: str) -> None:
    assert allowed_statement(sql)


@pytest.mark.parametrize("sql,rule", [
    ("delete from orders", "not_read"),
    ("UPDATE orders SET status = 'x'", "not_read"),
    ("insert into t values (1)", "not_read"),
    ("merge into t using s on t.id = s.id when matched then delete", "not_read"),
    ("truncate orders", "not_read"),
    ("drop table orders", "not_read"),
    ("create index on orders (id)", "not_read"),
    ("alter table orders add column x int", "not_read"),
    ("grant select on orders to public", "not_read"),
    ("copy orders to stdout", "not_read"),
    ("vacuum orders", "not_read"),
    ("begin; select 1; commit", "multi_statement"),
    ("explain select 1", "not_read"),
    ("select 1; select 2", "multi_statement"),
    ("select 1; drop table t", "multi_statement"),
    ("select * into copy_of_orders from orders", "select_into"),
    ("select * from orders for update", "locking_read"),
    ("select * from orders for share", "locking_read"),
    ("select * from orders for no key update", "locking_read"),
    ("select pg_sleep(10)", "forbidden_function"),
    ("select pg_sleep_for('1 minute')", "forbidden_function"),
    ("select pg_terminate_backend(1234)", "forbidden_function"),
    ("select pg_cancel_backend(1234)", "forbidden_function"),
    ("select nextval('orders_id_seq')", "forbidden_function"),
    ("select setval('orders_id_seq', 1)", "forbidden_function"),
    ("select lo_import('/etc/passwd')", "forbidden_function"),
    ("select dblink('dbname=other', 'select 1')", "forbidden_function"),
    ("select pg_read_file('/etc/passwd')", "forbidden_function"),
    ("select pg_advisory_lock(42)", "forbidden_function"),
    ("select set_config('work_mem', '1GB', false)", "forbidden_function"),
    ("with gone as (delete from t returning *) select * from gone", "forbidden_keyword"),
    ("select * from t where exists (update t set x = 1)", "forbidden_keyword"),
    ("set statement_timeout = 0", "not_read"),
    ("do $$ begin delete from t; end $$", "not_read"),
    ("call some_procedure()", "not_read"),
])
def test_writes_and_side_effects_are_refused(sql: str, rule: str) -> None:
    with pytest.raises(GuardrailError) as error:
        ensure_read_only_sql(sql)
    assert error.value.rule == rule
    assert error.value.hint


def test_empty_and_comment_only_sql_is_refused() -> None:
    for sql in ("", "   ", "-- nothing here\n", ";", "/* only a comment */"):
        with pytest.raises(GuardrailError):
            ensure_read_only_sql(sql)


def test_too_long_and_nul_are_refused() -> None:
    with pytest.raises(GuardrailError) as error:
        ensure_read_only_sql("select '" + "x" * 30000 + "'")
    assert error.value.rule == "length"
    with pytest.raises(GuardrailError) as error:
        ensure_read_only_sql("select 1\x00")
    assert error.value.rule == "binary"
    with pytest.raises(GuardrailError):
        ensure_read_only_sql(None)  # type: ignore[arg-type]


def test_returns_one_clean_statement() -> None:
    assert ensure_read_only_sql("  /* plan */ select 1 -- trailing\n") == "select 1"
    assert ensure_read_only_sql("select 1;") == "select 1"
    assert ensure_read_only_sql("select ';' as semi") == "select ';' as semi"


def test_strip_comments_keeps_literals_and_handles_nesting() -> None:
    assert strip_comments("select '-- not a comment' -- real\n").rstrip() == "select '-- not a comment'"
    assert strip_comments("a /* x /* y */ z */ b") == "a   b"
    assert strip_comments("select '/* keep */'") == "select '/* keep */'"


def test_split_statements_respects_literals_and_dollar_quotes() -> None:
    assert split_statements("select 1; select 2") == ["select 1", " select 2"]
    assert split_statements("select ';'") == ["select ';'"]
    assert split_statements("select $$;$$") == ["select $$;$$"]
    assert split_statements("select 1; -- ; \n") == ["select 1", " -- ; \n"]


def test_unquoted_words_ignores_literals_and_identifiers() -> None:
    assert unquoted_words('select "delete" from t') == ["select", "from", "t"]
    assert unquoted_words("select 'drop'") == ["select"]
    assert unquoted_words("select $q$ update $q$") == ["select"]


def test_blank_literals_keeps_offsets() -> None:
    text = "select 'abc' from t"
    blanked = blank_literals(text)
    assert len(blanked) == len(text)
    assert "'   '" in blanked
