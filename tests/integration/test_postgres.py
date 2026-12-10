"""Integration tests against a real PostgreSQL server.

Run with a DSN that points at a throw-away database::

    docker run --rm -d -p 5432:5432 -e POSTGRES_PASSWORD=postgres postgres:16
    DB_DOCTOR_TEST_DSN=postgresql://postgres:postgres@127.0.0.1:5432/postgres \\
        python -m pytest tests/integration -m integration -v

The tests create (and drop) the schema ``db_doctor_it`` and open their own
sessions to produce real locks and dead tuples. They never write outside it.
"""

from __future__ import annotations

import contextlib
import os
import threading
import time

import pytest

psycopg = pytest.importorskip("psycopg")

from db_doctor import checks as registry  # noqa: E402
from db_doctor import engine as runner  # noqa: E402
from db_doctor.drivers import connect  # noqa: E402
from db_doctor.drivers.postgres import PostgresConnection  # noqa: E402
from db_doctor.errors import QueryFailed  # noqa: E402
from db_doctor.models import Thresholds  # noqa: E402
from db_doctor.sqlset import statements  # noqa: E402

pytestmark = pytest.mark.integration

DSN = os.environ.get("DB_DOCTOR_TEST_DSN", "")
SCHEMA = "db_doctor_it"


@pytest.fixture(scope="session")
def dsn():
    if not DSN:
        pytest.skip("set DB_DOCTOR_TEST_DSN to run the PostgreSQL integration tests")
    return DSN


@pytest.fixture(scope="session")
def fixture_db(dsn):
    """A schema with every problem db-doctor claims to find."""
    conn = psycopg.connect(dsn, autocommit=True)
    conn.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
    conn.execute(f"CREATE SCHEMA {SCHEMA}")
    conn.execute(f"""
        CREATE TABLE {SCHEMA}.orders (
            id          serial PRIMARY KEY,
            customer_id integer,
            status      text,
            amount      numeric(12,2),
            created_at  timestamptz DEFAULT now(),
            payload     text
        )
    """)
    conn.execute(f"ALTER TABLE {SCHEMA}.orders SET (autovacuum_enabled = false)")
    conn.execute(f"""
        INSERT INTO {SCHEMA}.orders (id, customer_id, status, amount, payload)
        SELECT i, i % 100, 'paid', i * 1.1, repeat('x', 200)
        FROM generate_series(1, 20000) i
    """)
    # rows kept alive for the lock tests
    conn.execute(f"""
        INSERT INTO {SCHEMA}.orders (id, customer_id, status, amount)
        VALUES (900001, 1, 'lock', 1.0), (900002, 1, 'lock', 1.0)
    """)
    conn.execute(f"CREATE INDEX idx_it_customer ON {SCHEMA}.orders (customer_id)")
    conn.execute(f"CREATE INDEX idx_it_customer_dup ON {SCHEMA}.orders (customer_id)")
    conn.execute(f"CREATE INDEX idx_it_customer_status ON {SCHEMA}.orders (customer_id, status)")
    conn.execute(f"CREATE INDEX idx_it_status ON {SCHEMA}.orders (status)")
    conn.execute(f"CREATE INDEX idx_it_created ON {SCHEMA}.orders (created_at)")
    # A long transaction opened *before* the delete: this is what stops VACUUM
    # from removing dead rows in the real world, and what lets the dead-tuple
    # branch of the bloat check be tested deterministically.
    holder = psycopg.connect(dsn, autocommit=False)
    holder.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
    holder.execute(f"SELECT count(*) FROM {SCHEMA}.orders")

    # Delete 75% of the rows, then VACUUM ANALYZE:
    #  - the analyze refreshes reltuples to the live count, which is what lets
    #    the bloat estimate see the wasted pages,
    #  - the vacuum must leave the dead rows behind because of the holder
    #    snapshot, and reports them in n_dead_tup.
    conn.execute(f"DELETE FROM {SCHEMA}.orders WHERE id <= 15000")
    conn.execute(f"VACUUM (ANALYZE) {SCHEMA}.orders")
    _wait_for_dead_tuples(conn)

    conn.execute(f"""
        CREATE TABLE {SCHEMA}.events (id bigserial PRIMARY KEY, kind text, payload text)
    """)
    conn.execute(f"""
        INSERT INTO {SCHEMA}.events (kind, payload)
        SELECT 'k' || (i % 10), repeat('y', 100) FROM generate_series(1, 50000) i
    """)
    conn.execute(f"ANALYZE {SCHEMA}.events")

    # small enough that no check should ever flag it
    conn.execute(f"CREATE TABLE {SCHEMA}.tiny (id serial PRIMARY KEY, note text)")
    conn.execute(f"INSERT INTO {SCHEMA}.tiny (note) SELECT 'n' || i FROM generate_series(1, 100) i")
    conn.execute(f"ANALYZE {SCHEMA}.tiny")
    yield {"admin": conn, "holder": holder}
    holder.rollback()
    holder.close()
    conn.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
    conn.close()


@pytest.fixture
def live(dsn, fixture_db):
    conn = PostgresConnection.connect(_dsn_object(dsn), statement_timeout_s=15)
    yield conn
    conn.close()


@pytest.fixture
def ctx(live):
    return runner.build_context(live, Thresholds())


def _wait_for_dead_tuples(conn, timeout: float = 10.0) -> int:
    """The cumulative statistics system reports vacuum results about once a second."""
    deadline = time.time() + timeout
    dead = 0
    while time.time() < deadline:
        dead = conn.execute(
            "SELECT n_dead_tup FROM pg_stat_user_tables"
            " WHERE schemaname = %s AND relname = 'orders'",
            (SCHEMA,),
        ).fetchone()[0]
        if dead >= 1000:
            return dead
        time.sleep(0.3)
    return dead


def _dsn_object(text):
    from db_doctor.dsn import parse_dsn

    return parse_dsn(text)


# --------------------------------------------------------------------- the tool
def test_driver_sets_a_read_only_bounded_session(dsn):
    conn = connect(_dsn_object(dsn), statement_timeout_s=15)
    try:
        read_only = conn.execute("SHOW default_transaction_read_only")[0]
        assert list(read_only.values())[0] == "on"
        timeout = conn.execute("SHOW statement_timeout")[0]
        assert "15" in str(list(timeout.values())[0])
        with pytest.raises(QueryFailed):
            conn.execute(f"CREATE TABLE {SCHEMA}.should_fail (i int)")
    finally:
        conn.close()


def test_every_exported_statement_executes(live, ctx):
    """The SQL printed by --export-sql must actually run on the real server."""
    failures = []
    for sql in statements(registry.CHECKS, ctx):
        try:
            live.execute(sql)
        except QueryFailed as exc:  # pragma: no cover - the assertion reports it
            failures.append(str(exc).split("--- statement ---")[0].strip())
    assert failures == []


def test_index_check_finds_unused_duplicate_and_prefix(live, ctx):
    result = registry.BY_KEY["indexes"].run(live, ctx)
    assert result.error is None
    titles = " ".join(finding.title for finding in result.findings)
    assert "unused" in titles
    assert "duplicate" in titles
    assert "prefix-redundant" in titles

    unused = [f for f in result.findings if "unused" in f.title][0]
    names = {row["index_name"] for row in unused.rows}
    assert "idx_it_status" in names
    assert "idx_it_created" in names
    # the primary key must never be reported as unused
    assert not any(name.endswith("_pkey") for name in names)

    duplicate = [f for f in result.findings if "duplicate" in f.title][0]
    pair = {(row["index_name"], row["duplicate_of"]) for row in duplicate.rows}
    assert ("idx_it_customer", "idx_it_customer_dup") in pair


def test_bloat_check_estimates_reclaimable_space(live, ctx):
    ctx.thresholds.top_n = 20
    result = registry.BY_KEY["bloat"].run(live, ctx)
    assert result.error is None
    bloated = [f for f in result.findings if "bloated" in f.title]
    assert bloated, [f.title for f in result.findings]
    orders = [row for row in bloated[0].rows if row["schema_name"] == SCHEMA]
    assert orders, bloated[0].rows
    row = orders[0]
    assert row["table_name"] == "orders"
    assert row["bloat_pct"] >= 20.0
    assert row["reclaimable_bytes"] > 0
    assert result.metrics["reclaimable_bytes"] > 0


def test_bloat_check_reports_dead_tuples_a_vacuum_cannot_remove(live, ctx, fixture_db):
    """The fixture's holder transaction predates the delete, so VACUUM leaves the
    dead rows behind - exactly the situation the dead-tuple finding targets."""
    result = registry.BY_KEY["bloat"].run(live, ctx)
    assert result.error is None
    dead_findings = [f for f in result.findings if "dead tuples" in f.title]
    assert dead_findings, [f.title for f in result.findings]
    row = [r for r in dead_findings[0].rows if r["schema_name"] == SCHEMA][0]
    assert row["table_name"] == "orders"
    assert row["dead_rows"] >= 1000
    assert row["dead_pct"] >= 10.0


def test_seqscan_check_flags_a_large_table(live, ctx):
    for _ in range(5):
        live.execute(f"SELECT count(*) FROM {SCHEMA}.events")
    live.execute(f"ANALYZE {SCHEMA}.events")
    time.sleep(1.2)  # the cumulative statistics system flushes about once a second
    live.execute("SELECT 1")
    result = registry.BY_KEY["seqscan"].run(live, ctx)
    assert result.error is None
    flagged = [f for f in result.findings if f.rows]
    assert flagged, result.metrics
    names = {row["table_name"] for f in flagged for row in f.rows}
    assert "events" in names
    assert "tiny" not in names


def test_cache_check_reports_ratios_and_connections(live, ctx):
    result = registry.BY_KEY["cache"].run(live, ctx)
    assert result.error is None
    assert 0.0 <= result.metrics["cache_hit_pct"] <= 100.0
    assert result.metrics["shared_buffers_bytes"] > 0
    assert result.metrics["connection_pct"] >= 0.0


# --------------------------------------------------------------- locks and xacts
@contextlib.contextmanager
def blocking_chain(dsn, hold=10.0):
    """c1 (root, idle in transaction) <- c2 <- c3, plus a long-running query."""
    root = psycopg.connect(dsn, autocommit=False)
    root.execute(f"UPDATE {SCHEMA}.orders SET status='root' WHERE id=900001")
    pids = {"root": root.info.backend_pid}
    stop = threading.Event()
    conns = [root]

    def middle():
        conn = psycopg.connect(dsn, autocommit=False)
        conns.append(conn)
        try:
            conn.execute(f"UPDATE {SCHEMA}.orders SET status='mid' WHERE id=900002")
            pids["middle"] = conn.info.backend_pid
            conn.execute(f"UPDATE {SCHEMA}.orders SET status='mid' WHERE id=900001")
        except Exception:  # noqa: BLE001 - the transaction is rolled back on exit
            pass

    def leaf():
        time.sleep(0.6)
        conn = psycopg.connect(dsn, autocommit=False)
        conns.append(conn)
        try:
            pids["leaf"] = conn.info.backend_pid
            conn.execute(f"UPDATE {SCHEMA}.orders SET status='leaf' WHERE id=900002")
        except Exception:  # noqa: BLE001
            pass

    def slow_query():
        conn = psycopg.connect(dsn, autocommit=False)
        conns.append(conn)
        try:
            pids["slow"] = conn.info.backend_pid
            conn.execute("SELECT pg_sleep(%s)", (hold,))
        except Exception:  # noqa: BLE001
            pass

    threads = [threading.Thread(target=middle, daemon=True),
               threading.Thread(target=leaf, daemon=True),
               threading.Thread(target=slow_query, daemon=True)]
    for thread in threads:
        thread.start()

    # wait until both waiters are visible to the server
    probe = psycopg.connect(dsn, autocommit=True)
    deadline = time.time() + 10
    while time.time() < deadline:
        waiting = probe.execute(
            "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock'"
        ).fetchone()[0]
        if waiting >= 2:
            break
        time.sleep(0.2)
    probe.close()

    try:
        yield pids
    finally:
        stop.set()
        for conn in conns:
            try:
                conn.rollback()
                conn.close()
            except Exception:  # noqa: BLE001
                pass
        for thread in threads:
            thread.join(timeout=5)


def test_locks_check_reports_a_three_level_chain(dsn, live, ctx):
    ctx.thresholds.lock_wait_seconds = 0.1
    ctx.thresholds.top_n = 20
    with blocking_chain(dsn, hold=8.0) as pids:
        result = registry.BY_KEY["locks"].run(live, ctx)

    assert result.error is None
    assert result.findings, result.metrics
    finding = result.findings[0]
    chains = [row["chain"] for row in finding.rows]
    root, middle, leaf = pids["root"], pids["middle"], pids["leaf"]
    expected = f"{root} -> {middle} -> {leaf}"
    assert expected in chains, chains
    assert finding.severity in ("warning", "critical")
    assert result.metrics["blocked_sessions"] >= 2


def test_transactions_check_flags_idle_and_long_queries(dsn, live, ctx):
    ctx.thresholds.idle_in_xact_seconds = 1.0
    ctx.thresholds.long_query_seconds = 1.0
    with blocking_chain(dsn, hold=6.0) as pids:
        time.sleep(1.5)
        result = registry.BY_KEY["transactions"].run(live, ctx)

    assert result.error is None
    issues = {row["issue"] for finding in result.findings for row in finding.rows}
    assert "idle in transaction" in issues
    seen = {row["pid"] for finding in result.findings for row in finding.rows}
    assert pids["root"] in seen


# --------------------------------------------------------------------------- CLI
def test_cli_end_to_end_writes_a_markdown_report(dsn, tmp_path, fixture_db):
    from db_doctor import cli

    target = tmp_path / "report.md"
    code = cli.main(["--dsn", dsn, "--format", "markdown", "-o", str(target),
                     "--color", "never", "--top", "5"])
    text = target.read_text(encoding="utf-8")
    assert code in (0, 1, 2)
    assert text.startswith("# db-doctor report")
    assert "PostgreSQL" in text
    assert "## Summary" in text
    assert "orders" in text


def test_cli_json_report_is_valid(dsn, tmp_path, fixture_db):
    import json

    from db_doctor import cli

    target = tmp_path / "report.json"
    cli.main(["--dsn", dsn, "--format", "json", "-o", str(target)])
    payload = json.loads(target.read_text(encoding="utf-8"))
    assert payload["engine"] == "postgres"
    assert len(payload["checks"]) == 6
    assert any(check["findings"] for check in payload["checks"])


def test_cli_reports_a_connection_failure():
    from db_doctor import cli

    # nothing listens on port 1: the CLI must exit 5, not raise
    assert cli.main(["--dsn", "postgresql://app@127.0.0.1:1/demo",
                     "--checks", "locks", "--connect-timeout", "2"]) == 5
