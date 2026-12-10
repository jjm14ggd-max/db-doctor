"""Integration tests against a real MySQL 8.0 server.

Run with a DSN that points at a throw-away database::

    DB_DOCTOR_TEST_DSN_MYSQL=mysql://root@127.0.0.1:3306/db_doctor_it_my \\
        python -m pytest tests/integration -m integration -v

The tests create (and drop) the schema ``db_doctor_it_my`` and open their own
sessions to produce real lock waits and a deadlock. They never write outside it.
"""

from __future__ import annotations

import contextlib
import os
import threading
import time

import pytest

pymysql = pytest.importorskip("pymysql")

from db_doctor import checks as registry  # noqa: E402
from db_doctor import engine as runner  # noqa: E402
from db_doctor.drivers import connect  # noqa: E402
from db_doctor.errors import QueryFailed  # noqa: E402
from db_doctor.models import Thresholds  # noqa: E402
from db_doctor.sqlset import statements  # noqa: E402

pytestmark = pytest.mark.integration

DSN = os.environ.get("DB_DOCTOR_TEST_DSN_MYSQL", "")
SCHEMA = "db_doctor_it_my"


def _connect(autocommit=True):
    from db_doctor.dsn import parse_dsn

    kwargs = parse_dsn(DSN).mysql_kwargs()
    return pymysql.connect(autocommit=autocommit, **kwargs)


@pytest.fixture(scope="session")
def dsn():
    if not DSN:
        pytest.skip("set DB_DOCTOR_TEST_DSN_MYSQL to run the MySQL integration tests")
    if SCHEMA not in DSN:
        pytest.skip("the MySQL test DSN must point at the %s schema" % SCHEMA)
    os.environ.setdefault("TZ", "UTC")
    return DSN


@pytest.fixture(scope="session")
def fixture_db(dsn):
    """A schema with every problem db-doctor claims to find."""
    conn = _connect()
    cur = conn.cursor()
    cur.execute("SET FOREIGN_KEY_CHECKS = 0")
    cur.execute(f"DROP DATABASE IF EXISTS {SCHEMA}")
    cur.execute(f"CREATE DATABASE {SCHEMA} DEFAULT CHARACTER SET utf8mb4")
    cur.execute(f"USE {SCHEMA}")
    cur.execute(
        """
        CREATE TABLE orders (
            id          BIGINT PRIMARY KEY,
            customer_id INT,
            status      VARCHAR(20),
            amount      DECIMAL(12,2),
            coupon_code VARCHAR(20),
            created_at  DATETIME,
            payload     VARCHAR(255)
        ) ENGINE=InnoDB
        """
    )
    cur.executemany(
        "INSERT INTO orders VALUES (%s,%s,%s,%s,%s,%s,%s)",
        [(i, i % 100, "paid", i * 1.1, None, "2025-06-01 00:00:00", "x" * 200)
         for i in range(1, 20001)]
        + [(900001, 1, "lock", 1.0, None, "2025-06-01 00:00:00", None),
           (900002, 1, "lock", 1.0, None, "2025-06-01 00:00:00", None),
           (900003, 1, "lock", 1.0, None, "2025-06-01 00:00:00", None)]
    )
    # duplicate pair, prefix pair, and an index nothing ever reads
    cur.execute(f"CREATE INDEX idx_it_customer ON {SCHEMA}.orders (customer_id)")
    cur.execute(f"CREATE INDEX idx_it_customer_dup ON {SCHEMA}.orders (customer_id)")
    cur.execute(f"CREATE INDEX idx_it_amount ON {SCHEMA}.orders (amount)")
    cur.execute(f"CREATE INDEX idx_it_amount_status ON {SCHEMA}.orders (amount, status)")
    cur.execute(f"CREATE INDEX idx_it_never_read ON {SCHEMA}.orders (coupon_code)")
    conn.commit()

    # fragmentation: 30k rows in, 80% deleted
    cur.execute(f"CREATE TABLE {SCHEMA}.bloat_demo (id BIGINT PRIMARY KEY, payload VARCHAR(255))")
    cur.executemany(f"INSERT INTO {SCHEMA}.bloat_demo VALUES (%s,%s)",
                    [(i, "y" * 200) for i in range(1, 30001)])
    conn.commit()
    cur.execute(f"DELETE FROM {SCHEMA}.bloat_demo WHERE id > 6000")
    conn.commit()

    cur.execute(f"CREATE TABLE {SCHEMA}.events (id BIGINT PRIMARY KEY, kind VARCHAR(10), payload VARCHAR(100))")
    cur.executemany(f"INSERT INTO {SCHEMA}.events VALUES (%s,%s,%s)",
                    [(i, "k%d" % (i % 10), "z" * 90) for i in range(1, 50001)])
    # small enough that no check should ever flag it
    cur.execute(f"CREATE TABLE {SCHEMA}.tiny (id INT PRIMARY KEY, note VARCHAR(20))")
    cur.executemany(f"INSERT INTO {SCHEMA}.tiny VALUES (%s,%s)", [(i, "n%d" % i) for i in range(1, 101)])
    conn.commit()
    cur.execute(f"ANALYZE TABLE {SCHEMA}.orders, {SCHEMA}.bloat_demo, {SCHEMA}.events, {SCHEMA}.tiny")
    cur.execute("SET FOREIGN_KEY_CHECKS = 1")
    conn.commit()
    cur.close()
    conn.close()
    yield {}
    conn = _connect()
    conn.cursor().execute(f"DROP DATABASE IF EXISTS {SCHEMA}")
    conn.close()


@pytest.fixture
def live(dsn, fixture_db):
    from db_doctor.dsn import parse_dsn

    conn = connect(parse_dsn(dsn), statement_timeout_s=15)
    yield conn
    conn.close()


@pytest.fixture
def ctx(live):
    return runner.build_context(live, Thresholds())


# --------------------------------------------------------------------- the tool
def test_driver_sets_a_read_only_bounded_session(dsn):
    from db_doctor.dsn import parse_dsn

    conn = connect(parse_dsn(dsn), statement_timeout_s=15)
    try:
        read_only = conn.execute("SELECT @@SESSION.transaction_read_only AS ro")[0]
        assert str(list(read_only.values())[0]) == "1"
        timeout = conn.execute("SELECT @@SESSION.max_execution_time AS t")[0]
        assert int(list(timeout.values())[0]) == 15000
        with pytest.raises(QueryFailed):
            conn.execute(f"CREATE TABLE {SCHEMA}.should_fail (i INT)")
        with pytest.raises(QueryFailed):
            conn.execute(f"INSERT INTO {SCHEMA}.tiny VALUES (9999, 'x')")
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
    assert len(statements(registry.CHECKS, ctx)) == 10


def test_index_check_finds_unused_duplicate_and_prefix(live, ctx):
    result = registry.BY_KEY["indexes"].run(live, ctx)
    assert result.error is None
    titles = " ".join(finding.title for finding in result.findings)
    assert "unused" in titles
    assert "duplicate" in titles
    assert "prefix-redundant" in titles

    unused = [f for f in result.findings if "unused index" in f.title][0]
    names = {row["index_name"] for row in unused.rows}
    assert "idx_it_never_read" in names
    assert not any(name == "PRIMARY" for name in names)
    # the counters window must be reported so a 0 can be judged
    assert all(row.get("stats_age_seconds") is not None for row in unused.rows)

    duplicate = [f for f in result.findings if "duplicate" in f.title][0]
    pair = {(row["index_name"], row["duplicate_of"]) for row in duplicate.rows}
    assert ("idx_it_customer", "idx_it_customer_dup") in pair

    prefix = [f for f in result.findings if "prefix" in f.title][0]
    redundant = {row["index_name"] for row in prefix.rows}
    assert "idx_it_amount" in redundant


def test_bloat_check_estimates_reclaimable_space(live, ctx):
    ctx.thresholds.top_n = 20
    result = registry.BY_KEY["bloat"].run(live, ctx)
    assert result.error is None
    bloated = [f for f in result.findings if "bloated" in f.title]
    assert bloated, [f.title for f in result.findings]
    rows = [row for row in bloated[0].rows if row["table_name"] == "bloat_demo"]
    assert rows, bloated[0].rows
    assert rows[0]["bloat_pct"] >= 20.0
    assert rows[0]["free_bytes"] > 0


def test_seqscan_check_flags_a_large_table(live, ctx):
    for _ in range(3):
        live.execute(f"SELECT COUNT(*) FROM {SCHEMA}.events WHERE payload LIKE '%z%'")
    result = registry.BY_KEY["seqscan"].run(live, ctx)
    assert result.error is None
    flagged = [f for f in result.findings if f.rows]
    assert flagged, result.metrics
    names = {row["table_name"] for f in flagged for row in f.rows}
    assert "events" in names
    assert "tiny" not in names
    row = [r for f in flagged for r in f.rows if r["table_name"] == "events"][0]
    assert row["seq_scan"] > 0
    assert row["full_scans_est"] >= 1


def test_cache_check_reports_ratios_connections_and_deadlocks(live, ctx, dsn):
    _make_deadlock(dsn)
    result = registry.BY_KEY["cache"].run(live, ctx)
    assert result.error is None
    assert 0.0 <= result.metrics["cache_hit_pct"] <= 100.0
    assert result.metrics["buffer_pool_bytes"] > 0
    assert result.metrics["connection_pct"] >= 0.0
    # Innodb_deadlocks is not a status variable in 8.0.43; the error-1213 fallback
    # must still report the deadlock we just caused.
    assert result.metrics["deadlocks"] >= 1


# --------------------------------------------------------------- locks and xacts
@contextlib.contextmanager
def blocking_chain(dsn, hold=10.0):
    """root <- middle <- leaf, plus a long-running query and an idle transaction."""
    root = _connect(autocommit=False)
    cur = root.cursor()
    cur.execute("SET SESSION innodb_lock_wait_timeout = 600")
    cur.execute(f"SELECT id FROM {SCHEMA}.orders WHERE id = 900001 FOR UPDATE")
    pids = {"root": root.thread_id()}

    conns = [root]
    threads = []
    ready = threading.Event()
    stop = threading.Event()

    def middle():
        conn = _connect(autocommit=False)
        conns.append(conn)
        try:
            c = conn.cursor()
            c.execute("SET SESSION innodb_lock_wait_timeout = 600")
            c.execute(f"SELECT id FROM {SCHEMA}.orders WHERE id = 900002 FOR UPDATE")
            pids["middle"] = conn.thread_id()
            ready.set()
            c.execute(f"UPDATE {SCHEMA}.orders SET status = 'mid' WHERE id = 900001")
        except Exception:  # noqa: BLE001 - rolled back on exit
            pass

    def leaf():
        ready.wait(10)
        conn = _connect(autocommit=False)
        conns.append(conn)
        try:
            c = conn.cursor()
            c.execute("SET SESSION innodb_lock_wait_timeout = 600")
            pids["leaf"] = conn.thread_id()
            c.execute(f"UPDATE {SCHEMA}.orders SET status = 'leaf' WHERE id = 900002")
        except Exception:  # noqa: BLE001
            pass

    def slow():
        conn = _connect()
        conns.append(conn)
        try:
            pids["slow"] = conn.thread_id()
            conn.cursor().execute("SELECT SLEEP(%s)" % int(hold))
        except Exception:  # noqa: BLE001
            pass

    def idle():
        conn = _connect(autocommit=False)
        conns.append(conn)
        try:
            c = conn.cursor()
            c.execute(f"SELECT id FROM {SCHEMA}.orders WHERE id = 900003 FOR UPDATE")
            pids["idle"] = conn.thread_id()
            stop.wait(hold)
            conn.commit()
        except Exception:  # noqa: BLE001
            pass

    for target in (middle, leaf, slow, idle):
        thread = threading.Thread(target=target, daemon=True)
        thread.start()
        threads.append(thread)

    probe = _connect()
    probe_cursor = probe.cursor()
    deadline = time.time() + 10
    while time.time() < deadline:
        probe_cursor.execute("SELECT COUNT(*) FROM performance_schema.data_lock_waits")
        if probe_cursor.fetchone()[0] >= 2:
            break
        time.sleep(0.2)
    probe.close()

    try:
        yield pids
    finally:
        stop.set()
        for conn in conns:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
        for thread in threads:
            thread.join(timeout=5)


def _make_deadlock(dsn):
    a = _connect(autocommit=False)
    b = _connect(autocommit=False)
    try:
        a.cursor().execute(f"SELECT id FROM {SCHEMA}.orders WHERE id = 900001 FOR UPDATE")
        b.cursor().execute(f"SELECT id FROM {SCHEMA}.orders WHERE id = 900002 FOR UPDATE")
        outcome = {}

        def other():
            try:
                b.cursor().execute(f"UPDATE {SCHEMA}.orders SET status = 'b' WHERE id = 900001")
            except Exception as exc:  # noqa: BLE001
                outcome["b"] = exc

        thread = threading.Thread(target=other)
        thread.start()
        time.sleep(0.7)
        try:
            a.cursor().execute(f"UPDATE {SCHEMA}.orders SET status = 'a' WHERE id = 900002")
        except Exception as exc:  # noqa: BLE001
            outcome["a"] = exc
        thread.join(10)
    finally:
        for conn in (a, b):
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass


def test_locks_check_reports_a_three_level_chain(dsn, live, ctx):
    ctx.thresholds.lock_wait_seconds = 0.1
    ctx.thresholds.top_n = 20
    with blocking_chain(dsn, hold=6.0) as pids:
        time.sleep(1.5)
        result = registry.BY_KEY["locks"].run(live, ctx)

    assert result.error is None
    assert result.findings, result.metrics
    finding = result.findings[0]
    chains = [row["chain"] for row in finding.rows]
    expected = f"{pids['root']} -> {pids['middle']} -> {pids['leaf']}"
    assert expected in chains, chains
    assert finding.severity in ("warning", "critical")
    assert result.metrics["blocked_sessions"] >= 2
    # the blocker's own transaction age must come from INNODB_TRX, not be empty
    assert max(row["blocker_xact_seconds"] for row in finding.rows) >= 1


def test_transactions_check_flags_idle_and_long_queries(dsn, live, ctx):
    ctx.thresholds.idle_in_xact_seconds = 1.0
    ctx.thresholds.long_query_seconds = 1.0
    ctx.thresholds.long_xact_seconds = 1.0
    with blocking_chain(dsn, hold=8.0) as pids:
        # PROCESSLIST.TIME is whole seconds: wait past 2 so "> 1" is true
        time.sleep(2.5)
        result = registry.BY_KEY["transactions"].run(live, ctx)

    assert result.error is None
    issues = {row["issue"] for finding in result.findings for row in finding.rows}
    assert "idle in transaction" in issues
    seen = {row["pid"] for finding in result.findings for row in finding.rows}
    assert pids["root"] in seen
    assert pids["slow"] in seen


# --------------------------------------------------------------------------- CLI
def test_cli_end_to_end_writes_a_markdown_report(dsn, tmp_path, fixture_db):
    from db_doctor import cli

    target = tmp_path / "report.md"
    code = cli.main(["--dsn", dsn, "--format", "markdown", "-o", str(target),
                     "--color", "never", "--top", "5"])
    text = target.read_text(encoding="utf-8")
    assert code in (0, 1, 2)
    assert text.startswith("# db-doctor report")
    assert "MySQL" in text
    assert "## Summary" in text
    assert "orders" in text


def test_cli_json_report_is_valid(dsn, tmp_path, fixture_db):
    import json

    from db_doctor import cli

    target = tmp_path / "report.json"
    cli.main(["--dsn", dsn, "--format", "json", "-o", str(target)])
    payload = json.loads(target.read_text(encoding="utf-8"))
    assert payload["engine"] == "mysql"
    assert payload["server_version"].startswith("8.")
    assert len(payload["checks"]) == 6
    assert any(check["findings"] for check in payload["checks"])
